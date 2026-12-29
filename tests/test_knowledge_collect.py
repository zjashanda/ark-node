from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from ark_node import _upload_lstest_patch as uploader
from ark_node import knowledge_collect as kc


def _write(root: Path, rel: str, data: bytes | str = b"x") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


class InventoryHashTests(unittest.TestCase):
    def test_same_content_different_creation_time_is_stable(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            root_a, root_b = Path(a), Path(b)
            _write(root_a, "history/h.md", "# h\n")
            _write(root_a, "logs/l.log", "line\n")
            _write(root_b, "logs/l.log", "line\n")
            _write(root_b, "history/h.md", "# h\n")
            inv_a = kc.collect_root(root_a)["inventory"]
            inv_b = kc.collect_root(root_b)["inventory"]
            self.assertEqual(inv_a["inventory_sha256"], inv_b["inventory_sha256"])

    def test_walk_order_does_not_change_hash(self):
        entries = [
            {"path": "b/x.log", "sha256": "1" * 64, "bytes": 1, "disposition": "SUPPORTING_EVIDENCE"},
            {"path": "a/x.json", "sha256": "2" * 64, "bytes": 2, "disposition": "CANDIDATE"},
        ]
        self.assertEqual(kc.inventory_hash(entries), kc.inventory_hash(list(reversed(entries))))

    def test_changing_snapshot_changes_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/l.log", "one\n")
            first = kc.collect_root(root)["inventory"]["inventory_sha256"]
            _write(root, "logs/l.log", "two-different\n")
            second = kc.collect_root(root)["inventory"]["inventory_sha256"]
            self.assertNotEqual(first, second)


class RecursiveCollectTests(unittest.TestCase):
    def test_collects_arbitrary_root_and_nested_files_not_only_named_subtrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "README.md", "# root file\n")
            _write(root, "history/old.md", "hist\n")
            _write(root, "logs/run.log", "log\n")
            _write(root, "result/20260101/out.csv", "a,b\n")
            _write(root, "scripts/build.sh", "echo hi\n")
            _write(root, "custom/deep/note.txt", "nested\n")
            collection = kc.collect_root(root)
            paths = {item["path"] for item in collection["entries"]}
            for expected in (
                "README.md", "history/old.md", "logs/run.log",
                "result/20260101/out.csv", "scripts/build.sh", "custom/deep/note.txt",
            ):
                self.assertIn(expected, paths)

    def test_sensitive_file_is_accounted_as_rejected_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/run.log", "ok\n")
            _write(root, ".env", "SECRET=1\n")
            _write(root, "config/id_rsa", "key\n")
            inv = kc.collect_root(root)["inventory"]
            rejected = {item["path"] for item in inv["rejected"]}
            self.assertIn("config/id_rsa", rejected)
            self.assertTrue(all("reason" in item for item in inv["rejected"]))

    def test_coverage_identity_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/run.log", "ok\n")
            _write(root, "id_rsa", "key\n")
            inv = kc.collect_root(root)["inventory"]
            self.assertEqual(
                inv["requested"],
                inv["collected"] + len(inv["rejected"]) + len(inv["unreadable"]) + len(inv["skipped"]),
            )
            self.assertLess(inv["coverage_ratio"], 1.0)

    def test_script_only_does_not_claim_execution_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "scripts/build.sh", "echo hi\n")
            _write(root, "scripts/run.py", "print(1)\n")
            inv = kc.collect_root(root)["inventory"]
            self.assertTrue(inv["script_only"])
            self.assertFalse(inv["has_execution_evidence"])
            self.assertEqual(
                {item["disposition"] for item in kc.collect_root(root)["entries"]},
                {kc.SCRIPT_DISPOSITION},
            )

    def test_excluded_path_is_accounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/keep.log", "k\n")
            _write(root, "logs/drop.log", "d\n")
            inv = kc.collect_root(root, excludes=["logs/drop.log"])["inventory"]
            skipped = {item["path"] for item in inv["skipped"]}
            self.assertIn("logs/drop.log", skipped)
            self.assertEqual(inv["collected"], 1)


class StableIdentityTests(unittest.TestCase):
    def _manifest(self, created_at: str, inventory: str) -> dict:
        return {
            "node": "bszT14",
            "workspace": "noahsark",
            "task_id": "T1",
            "run_id": "r1",
            "source_kind": "execution-evidence",
            "inventory_sha256": inventory,
            "created_at": created_at,
            "uploader": {"node": "bszT14", "created_at": created_at},
        }

    def test_upload_key_is_stable_across_created_at(self):
        a = self._manifest("2026-12-29 10:00:00", "a" * 64)
        b = self._manifest("2026-12-29 10:00:05", "a" * 64)
        self.assertEqual(kc.stable_upload_key(a), kc.stable_upload_key(b))

    def test_upload_key_changes_when_snapshot_changes(self):
        a = self._manifest("2026-12-29 10:00:00", "a" * 64)
        b = self._manifest("2026-12-29 10:00:00", "b" * 64)
        self.assertNotEqual(kc.stable_upload_key(a), kc.stable_upload_key(b))

    def test_volatile_key_is_stripped_from_identity(self):
        identity = kc.stable_identity(self._manifest("2026-12-29 10:00:00", "a" * 64))
        self.assertNotIn("created_at", identity)
        self.assertNotIn("created_at", identity["uploader"])


class ProvenanceSeparationTests(unittest.TestCase):
    def test_provenance_and_source_kind_are_independent(self):
        provenance = kc.provenance_block(
            node="bszT14", workspace="noahsark", task_id="T1", run_id="r1",
            commit="abc1234", source_kind="execution-evidence",
        )
        self.assertEqual(provenance["node"], "bszT14")
        self.assertEqual(provenance["source_kind_ref"], "execution-evidence")
        self.assertIn("source_kind_ref", provenance)

    def test_missing_provenance_uses_navs_markers(self):
        provenance = kc.provenance_block()
        self.assertNotIn("", provenance.values())
        self.assertNotIn(None, provenance.values())
        self.assertEqual(provenance["workspace"], kc.NA_WORKSPACE)
        self.assertEqual(provenance["task_id"], kc.NA_TASK)


class VendoredCopyTests(unittest.TestCase):
    def test_lstest_vendored_collector_is_byte_identical(self):
        here = Path(__file__).resolve()
        ark_copy = here.parent.parent / "ark_node" / "knowledge_collect.py"
        lstest_copy = here.parent.parent.parent / "lstest" / "scripts" / "knowledge_collect.py"
        if not lstest_copy.is_file():
            self.skipTest("lstest checkout not present")
        self.assertEqual(
            ark_copy.read_bytes().replace(b"\r\n", b"\n"),
            lstest_copy.read_bytes().replace(b"\r\n", b"\n"),
        )


    def test_upload_key_is_stable_across_base_snapshot(self):
        base = {
            "node": "bszT14", "workspace": "noahsark", "task_id": "T1", "run_id": "r1",
            "source_kind": "document", "inventory_sha256": "a" * 64,
            "created_at": "2026-12-29 10:00:00",
        }
        first = dict(base, base_snapshot_id="snap-before-seal")
        second = dict(base, base_snapshot_id="snap-after-our-own-seal",
                      created_at="2026-12-29 10:00:09")
        self.assertEqual(kc.stable_upload_key(first), kc.stable_upload_key(second))


class _FakeStorage:
    """In-memory 8090 stand-in for the uploader idempotency tests (no network)."""

    def __init__(self, group_id: str = "kg-test", group_key: str = "gk-test",
                 workspace: str = "noahsark") -> None:
        self.group = {"group_id": group_id, "group_key": group_key,
                      "workspace": workspace, "current_snapshot_id": ""}
        self.snapshots: dict[str, dict] = {}
        self.blobs: set[tuple[str, str]] = set()
        self.batches: dict[str, dict] = {}
        self.blob_puts = 0
        self.put_digests: list[str] = []
        self.batch_posts = 0
        self.snapshot_seals = 0
        self.fail_seal_once = False
        self.fail_seal_status = 503

    def resolve(self, api, node, token, manifest, group_id="", timeout=30, **kwargs):
        current = self.group["current_snapshot_id"]
        snapshot = self.snapshots[current] if current else None
        return dict(self.group), snapshot

    def blob_exists(self, api, node, token, workspace, sha256, timeout=30, **kwargs):
        return (workspace, sha256) in self.blobs

    def put_blob(self, api, node, token, workspace, sha256, data, **kwargs):
        self.blobs.add((workspace, sha256))
        self.blob_puts += 1
        self.put_digests.append(sha256)
        return 200, {}

    def get_batch(self, api, node, token, batch_id, **kwargs):
        return self.batches.get(batch_id)

    def request_json(self, api, method, path, node, token="", payload=None, timeout=60, **kwargs):
        if method == "GET" and path.endswith("/batches"):
            return 200, {"batches": [
                {"batch_id": record["batch_id"], "batch": record}
                for record in self.batches.values()
                if record.get("group_id") == self.group["group_id"]
            ]}
        if method == "GET" and "/snapshots/" in path:
            snapshot_id = path.rsplit("/", 1)[-1]
            snapshot = self.snapshots.get(snapshot_id)
            if snapshot is None:
                raise uploader.UploadError(f"snapshot {snapshot_id} 不存在", 404, "snapshot_not_found")
            return 200, {"snapshot": snapshot}
        if method == "POST" and path.endswith("/batches"):
            self.batch_posts += 1
            batch_id = "bat-" + hashlib.sha256(payload["batch_key"].encode()).hexdigest()[:24]
            if batch_id in self.batches:
                return 200, {"state": "existing", "batch": self.batches[batch_id]}
            self.batches[batch_id] = {
                "batch_id": batch_id, "state": "OPEN", "trace_id": payload.get("trace_id"),
                "group_id": self.group["group_id"],
                "base_snapshot_id": payload.get("base_snapshot_id"),
                "execution_context": payload.get("execution_context") or {},
                "changes": list(payload["changes"]),
            }
            return 200, {"batch": self.batches[batch_id]}
        if method == "POST" and path.endswith("/seal"):
            if self.fail_seal_once:
                self.fail_seal_once = False
                raise uploader.UploadError("seal unavailable", self.fail_seal_status, "unavailable")
            batch_id = path.split("/batches/", 1)[1].split("/seal")[0]
            batch = self.batches[batch_id]
            parent = batch.get("base_snapshot_id") or ""
            merged = {item["path"]: item for item in self.snapshots.get(parent, {}).get("files", [])}
            for change in batch["changes"]:
                merged[change["path"]] = {
                    "path": change["path"], "sha256": change["sha256"],
                    "bytes": change["bytes"], "disposition": change["disposition"],
                }
            files = [merged[key] for key in sorted(merged)]
            snapshot_id = "snap-" + hashlib.sha256(
                (batch_id + json.dumps(files, sort_keys=True)).encode()).hexdigest()[:24]
            snapshot = {"snapshot_id": snapshot_id, "group_id": self.group["group_id"],
                        "files": files, "trigger_batch_id": batch_id,
                        "member_batch_ids": [batch_id],
                        "base_snapshot_id": parent}
            self.snapshots[snapshot_id] = snapshot
            self.snapshot_seals += 1
            batch["state"] = "SEALED"
            batch["snapshot_id"] = snapshot_id
            batch["trigger_batch_id"] = batch_id
            self.group["current_snapshot_id"] = snapshot_id
            return 200, {"state": "SEALED", "snapshot": snapshot, "batch": batch}
        raise AssertionError(f"unexpected request {method} {path}")

    def patched(self):
        return mock.patch.multiple(
            uploader,
            _resolve_group=self.resolve,
            _blob_exists=self.blob_exists,
            _put_blob=self.put_blob,
            _get_batch=self.get_batch,
            _request_json=self.request_json,
        )


class UploadGroupIdempotencyTests(unittest.TestCase):
    def _build(self, root: Path, content: str):
        sample = root / "sample.md"
        sample.write_bytes(content.encode("utf-8"))
        manifest, payloads = uploader.build_manifest(
            node="n1", hostname="n1", task="T1", run="R1", base_commit="",
            base_version="", files=[sample], checks={}, log_sample=[],
            log_sample_note="", root=root, source_kind="document",
        )
        return manifest, payloads

    def _upload(self, manifest, payloads):
        return uploader.upload_group(
            api="http://fake", node="n1", token="", manifest=manifest, payloads=payloads,
        )

    def test_same_content_cross_second_retry_after_seal_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            fake = _FakeStorage()
            with fake.patched():
                first, _ = self._upload(manifest, payloads)
                self.assertEqual(first["state"], "SEALED")
                snap0 = first["snapshot"]["snapshot_id"]
                batch0 = first["batch"]["batch_id"]
                puts0, posts0, seals0 = fake.blob_puts, fake.batch_posts, fake.snapshot_seals
                retry_manifest = dict(manifest, created_at="2026-12-29 23:59:59")
                retry, _ = self._upload(retry_manifest, payloads)
            self.assertEqual(retry["state"], "already_sealed")
            self.assertEqual(retry["snapshot"]["snapshot_id"], snap0)
            # PRD-0098: a no-op retry must still surface the real linked batch so
            # the 8091 extraction-job lookup can find the prior job, not batch=None.
            self.assertIsNotNone(retry["batch"])
            self.assertEqual(retry["batch"]["batch_id"], batch0)
            self.assertEqual(fake.blob_puts, puts0)
            self.assertEqual(fake.batch_posts, posts0)
            self.assertEqual(fake.snapshot_seals, seals0)
            self.assertEqual(retry["blobs"]["uploaded"], 0)

    def test_cross_second_retry_linked_batch_matches_prior_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            fake = _FakeStorage()
            with fake.patched():
                first, _ = self._upload(manifest, payloads)
                batch0 = first["batch"]["batch_id"]
                snap0 = first["snapshot"]["snapshot_id"]
                retry_manifest = dict(manifest, created_at="2026-12-30 00:00:01")
                retry, _ = self._upload(retry_manifest, payloads)
            self.assertEqual(retry["state"], "already_sealed")
            resolved = retry["batch"]
            self.assertEqual(resolved["batch_id"], batch0)
            self.assertEqual(resolved["state"], "SEALED")
            self.assertEqual(resolved["snapshot_id"], snap0)
            self.assertEqual(retry["snapshot"]["snapshot_id"], snap0)

    def test_already_sealed_with_snapshot_batch_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            fake = _FakeStorage()
            with fake.patched():
                first, _ = self._upload(manifest, payloads)
                batch0 = first["batch"]["batch_id"]
                fake.batches[batch0]["snapshot_id"] = "snap-tampered"
                retry_manifest = dict(manifest, created_at="2026-12-30 00:00:02")
                with self.assertRaises(uploader.UploadError) as caught:
                    self._upload(retry_manifest, payloads)
            self.assertEqual(caught.exception.code, "unverifiable_sealed_batch")

    def test_already_sealed_without_trigger_batch_id_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            fake = _FakeStorage()
            with fake.patched():
                first, _ = self._upload(manifest, payloads)
                snap0 = first["snapshot"]["snapshot_id"]
                del fake.snapshots[snap0]["trigger_batch_id"]
                retry_manifest = dict(manifest, created_at="2026-12-30 00:00:03")
                with self.assertRaises(uploader.UploadError) as caught:
                    self._upload(retry_manifest, payloads)
            self.assertEqual(caught.exception.code, "unverifiable_sealed_batch")

    def test_changed_content_creates_new_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = _FakeStorage()
            with fake.patched():
                manifest_a, payloads_a = self._build(root, "original\n")
                first, _ = self._upload(manifest_a, payloads_a)
                snap_a = first["snapshot"]["snapshot_id"]
                manifest_b, payloads_b = self._build(root, "changed\n")
                second, _ = self._upload(manifest_b, payloads_b)
            self.assertEqual(second["state"], "SEALED")
            self.assertNotEqual(second["snapshot"]["snapshot_id"], snap_a)
            self.assertEqual(fake.snapshot_seals, 2)

    def test_legitimate_reversion_creates_new_snapshot_not_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = _FakeStorage()
            with fake.patched():
                manifest_a, payloads_a = self._build(root, "original\n")
                first, _ = self._upload(manifest_a, payloads_a)
                snap_a = first["snapshot"]["snapshot_id"]
                manifest_b, payloads_b = self._build(root, "changed\n")
                second, _ = self._upload(manifest_b, payloads_b)
                snap_b = second["snapshot"]["snapshot_id"]
                manifest_rev, payloads_rev = self._build(root, "original\n")
                reverted, _ = self._upload(manifest_rev, payloads_rev)
                current = fake.group["current_snapshot_id"]
                current_files = {f["path"]: f for f in fake.snapshots[current]["files"]}
            self.assertEqual(reverted["state"], "SEALED")
            self.assertNotEqual(reverted["snapshot"]["snapshot_id"], snap_b)
            self.assertNotEqual(reverted["snapshot"]["snapshot_id"], snap_a)
            sample_sha = hashlib.sha256(b"original\n").hexdigest()
            self.assertEqual(current_files["sample.md"]["sha256"], sample_sha)
            self.assertEqual(fake.snapshot_seals, 3)

    def test_later_upload_in_same_group_does_not_misattribute_earlier_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = _FakeStorage()
            with fake.patched():
                manifest_a, payloads_a = self._build(root, "alpha\n")
                first, _ = self._upload(manifest_a, payloads_a)
                batch_a = first["batch"]["batch_id"]
                snap_a = first["snapshot"]["snapshot_id"]
                extra = root / "extra.md"
                extra.write_bytes(b"beta\n")
                manifest_b, payloads_b = uploader.build_manifest(
                    node="n1", hostname="n1", task="T1", run="R1", base_commit="",
                    base_version="", files=[extra], checks={}, log_sample=[],
                    log_sample_note="", root=root, source_kind="document",
                )
                second, _ = self._upload(manifest_b, payloads_b)
                self.assertEqual(second["state"], "SEALED")
                self.assertNotEqual(second["snapshot"]["snapshot_id"], snap_a)
                retry, _ = self._upload(
                    dict(manifest_a, created_at="2026-12-30 01:00:00"), payloads_a)
            self.assertEqual(retry["state"], "already_sealed")
            self.assertEqual(retry["batch"]["batch_id"], batch_a)
            self.assertEqual(retry["snapshot"]["snapshot_id"], snap_a)
            self.assertEqual(fake.snapshot_seals, 2)

    def test_linked_batch_without_upload_key_is_not_borrowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            fake = _FakeStorage()
            with fake.patched():
                first, _ = self._upload(manifest, payloads)
                batch0 = first["batch"]["batch_id"]
                del fake.batches[batch0]["execution_context"]["upload_key"]
                with self.assertRaises(uploader.UploadError) as caught:
                    self._upload(dict(manifest, created_at="2026-12-30 01:30:00"), payloads)
            self.assertEqual(caught.exception.code, "unverifiable_sealed_batch")

    def test_retry_after_failed_seal_resumes_the_same_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, payloads = self._build(root, "original\n")
            sample_sha = hashlib.sha256(b"original\n").hexdigest()
            fake = _FakeStorage()
            with fake.patched():
                fake.fail_seal_once = True
                with self.assertRaises(uploader.UploadError) as caught:
                    self._upload(manifest, payloads)
                self.assertEqual(caught.exception.status, 503)
                batches_after_failure = len(fake.batches)
                summary, _ = self._upload(
                    dict(manifest, created_at="2026-12-30 02:00:00"), payloads)
            self.assertEqual(summary["state"], "SEALED")
            self.assertEqual(len(fake.batches), batches_after_failure)
            self.assertEqual(fake.put_digests.count(sample_sha), 1)
            self.assertEqual(fake.snapshot_seals, 1)


class UnreadableDirectoryTests(unittest.TestCase):
    def test_unreadable_directory_is_accounted_not_silently_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/keep.log", "k\n")
            blocked = root / "locked-area"
            blocked.mkdir()
            real_walk = kc._os_walk

            def fake_walk(base, on_error=None):
                if on_error is not None:
                    on_error(PermissionError(13, "Permission denied", str(blocked)))
                return real_walk(base)

            with mock.patch.object(kc, "_os_walk", fake_walk):
                inv = kc.collect_root(root)["inventory"]
            self.assertEqual([item["path"] for item in inv["unreadable"]], ["locked-area"])
            self.assertTrue(inv["unreadable"][0]["reason"].startswith("walk_failed:"))
            self.assertEqual(
                inv["requested"],
                inv["collected"] + len(inv["rejected"]) + len(inv["unreadable"]) + len(inv["skipped"]),
            )
            self.assertLess(inv["coverage_ratio"], 1.0)


class CollectorProvenanceTests(unittest.TestCase):
    def test_historical_subtrees_are_collected_history_not_declared_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "history/20260101/old.md", "old\n")
            _write(root, "result/20260101/out.csv", "a,b\n")
            inv = kc.collect_root(root)["inventory"]
            self.assertEqual(inv["origin"], kc.ORIGIN_HISTORICAL)
            self.assertEqual(inv["mode"], kc.COLLECT_MODE_RECURSIVE)
            self.assertEqual(inv["origin_counts"][kc.ORIGIN_HISTORICAL], 2)
            self.assertEqual(inv["origin_counts"][kc.ORIGIN_DECLARED], 0)

    def test_mixed_tree_reports_mixed_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "logs/run.log", "l\n")
            _write(root, "docs/plan.md", "# p\n")
            inv = kc.collect_root(root)["inventory"]
            self.assertEqual(inv["origin"], kc.ORIGIN_MIXED)

    def test_recursive_manifest_records_collector_mode_and_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "history/old.md", "old\n")
            collection = kc.collect_root(root)
            manifest, _ = uploader.build_manifest(
                node="n1", hostname="n1", task="T1", run="R1", base_commit="",
                base_version="", files=[], checks={}, log_sample=[], log_sample_note="",
                root=root, source_kind="document", collection=collection,
            )
            collector = manifest["provenance"]["collector"]
            self.assertEqual(collector["mode"], kc.COLLECT_MODE_RECURSIVE)
            self.assertEqual(collector["origin"], kc.ORIGIN_HISTORICAL)
            self.assertEqual(collector["tool"], kc.COLLECTOR_TOOL)
            self.assertEqual(collector["schema"], kc.COLLECT_SCHEMA)
            self.assertEqual(manifest["provenance"]["source_kind_ref"], "document")

    def test_explicit_files_report_declared_run_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = _write(root, "docs/plan.md", "# p\n")
            manifest, _ = uploader.build_manifest(
                node="n1", hostname="n1", task="T1", run="R1", base_commit="",
                base_version="", files=[target], checks={}, log_sample=[],
                log_sample_note="", root=root, source_kind="document",
            )
            collector = manifest["provenance"]["collector"]
            self.assertEqual(collector["mode"], kc.COLLECT_MODE_EXPLICIT)
            self.assertEqual(collector["origin"], kc.ORIGIN_DECLARED)

    def test_missing_collector_metadata_uses_extension_markers(self):
        provenance = kc.provenance_block()
        collector = provenance["collector"]
        for value in collector.values():
            self.assertTrue(value.startswith("NA-"), value)
        self.assertEqual(collector["mode"], kc.NA_COLLECTOR_MODE)
        self.assertEqual(provenance["source_kind_ref"], kc.NA_SOURCE_KIND_REF)


class _RecordingResponse:
    def __init__(self, status: int, body: bytes, headers: dict | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_RecordingResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def _http_error(url: str, status: int, body: bytes = b"{}",
                headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "error", headers or {}, io.BytesIO(body))


class NetworkRetryTests(unittest.TestCase):
    def _patched(self, responder, slept):
        return (
            mock.patch.object(uploader.urllib.request, "urlopen", responder),
            mock.patch.object(uploader, "_sleep", slept.append),
        )

    def test_429_retry_after_is_honoured(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            if len(attempts) == 1:
                raise _http_error(request.full_url, 429, b'{"error":"rate_limited"}',
                                  {"Retry-After": "7"})
            return _RecordingResponse(200, b'{"ok": true}')

        urlopen_patch, sleep_patch = self._patched(responder, slept)
        with urlopen_patch, sleep_patch:
            status, body = uploader._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(len(attempts), 2)
        self.assertEqual(slept, [7.0])

    def test_retries_stop_after_two_retries(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            raise _http_error(request.full_url, 503, b'{"error":"down"}')

        urlopen_patch, sleep_patch = self._patched(responder, slept)
        with urlopen_patch, sleep_patch:
            with self.assertRaises(uploader.UploadError) as caught:
                uploader._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(slept), 2)

    def test_auth_error_is_never_retried(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            raise _http_error(request.full_url, 401, b'{"error":"unauthorized"}',
                              {"Retry-After": "1"})

        urlopen_patch, sleep_patch = self._patched(responder, slept)
        with urlopen_patch, sleep_patch:
            with self.assertRaises(uploader.UploadError) as caught:
                uploader._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(slept, [])

    def test_transport_failure_is_retried_then_succeeds(self):
        attempts: list[str] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            attempts.append(request.full_url)
            if len(attempts) < 3:
                raise urllib.error.URLError("connection reset")
            return _RecordingResponse(200, b'{"ok": true}')

        urlopen_patch, sleep_patch = self._patched(responder, slept)
        with urlopen_patch, sleep_patch:
            status, _ = uploader._request_json("http://fake", "GET", "/v1/x", "n1")
        self.assertEqual(status, 200)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(slept), 2)

    def test_blob_put_retry_replays_the_same_content_addressed_request(self):
        seen: list[tuple[str, bytes]] = []
        slept: list[float] = []

        def responder(request, timeout=None):
            seen.append((request.full_url, request.data))
            if len(seen) == 1:
                raise _http_error(request.full_url, 429, b'{"error":"rate_limited"}',
                                  {"Retry-After": "0"})
            return _RecordingResponse(200, b'{"ok": true}')

        urlopen_patch, sleep_patch = self._patched(responder, slept)
        with urlopen_patch, sleep_patch:
            status, _ = uploader._put_blob("http://fake", "n1", "", "noahsark",
                                           "a" * 64, b"payload")
        self.assertEqual(status, 200)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])


class ReceiptLinkTests(unittest.TestCase):
    def test_receipt_carries_inventory_version_and_source_links_to_the_job_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = _write(root, "04-artifacts/out.csv", "a,b\n")
            manifest, payloads = uploader.build_manifest(
                node="n1", hostname="n1", task="T1", run="R1", base_commit="",
                base_version="2.9.44", files=[sample], checks={}, log_sample=[],
                log_sample_note="", root=root, source_kind="document",
            )
            fake = _FakeStorage()
            with fake.patched():
                summary, final_manifest = uploader.upload_group(
                    api="http://fake", node="n1", token="", manifest=manifest,
                    payloads=payloads,
                )
            batch = fake.batches[summary["batch"]["batch_id"]]
            link = final_manifest["source_links"][0]
            self.assertEqual(final_manifest["version"], "2.9.44")
            self.assertEqual(final_manifest["inventory_sha256"], manifest["inventory_sha256"])
            self.assertEqual(link["version"], "2.9.44")
            self.assertEqual(link["inventory_sha256"], manifest["inventory_sha256"])
            self.assertEqual(link["evidence"], final_manifest["meta_path"])
            self.assertTrue(link["knowledge"].endswith(":" + final_manifest["upload_key"]))
            self.assertEqual(batch["execution_context"]["version"], "2.9.44")
            self.assertEqual(batch["execution_context"]["inventory_sha256"],
                             manifest["inventory_sha256"])
            self.assertEqual(batch["execution_context"]["source_links"],
                             final_manifest["source_links"])


if __name__ == "__main__":
    unittest.main()
