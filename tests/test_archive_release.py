from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import archive_release as ar  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def make_release(base: Path, version: str = "2.9.1") -> Path:
    rel = base / "release"
    write(rel / "index.json", json.dumps({"version": version}))
    write(rel / "index.md", "# index\n")
    write(rel / "manifest.json", json.dumps({"version": version}))
    write(
        rel / "release-manifest.json",
        json.dumps(
            {
                "version": version,
                "repos": {
                    "ark-kb": {
                        "commit": "812d1f",
                        "bundle": "ark-kb-812d1f.bundle",
                        "sha256": "a" * 64,
                        "bytes": 1024,
                    }
                },
            }
        ),
    )
    write(rel / "agent-layers" / "generic" / "v1.0.0" / "manifest.json", "{}")
    write(rel / "agent-layers" / "generic" / "v1.0.0" / "l2.md", "l2\n")
    write(rel / "agent-layers" / "generic" / "v1.0.0" / "l3.md", "l3\n")
    write(rel / "services" / "storage.json", json.dumps({"version": "1.3.0"}))
    write(rel / "agent-rules.json", json.dumps({"version": version}))
    # bundle 必须留在 OSS，不应进入 git 归档
    write(rel / "ark-kb-812d1f.bundle", "not-a-real-bundle")
    return rel


class ArchiveReleaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.archive = self.base / "ark-releases"
        (self.archive / "releases").mkdir(parents=True)
        (self.archive / "channels").mkdir()
        self.rel = make_release(self.base)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_main(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ar.main(argv)
        return code, out.getvalue()

    def snapshot(self, *extra: str) -> tuple[int, str]:
        return self.run_main(
            [
                "snapshot",
                "--release-dir",
                str(self.rel),
                "--archive-repo",
                str(self.archive),
                "--version",
                "2.9.1",
                "--source-repo",
                str(self.base),
                *extra,
            ]
        )

    def test_dry_run_does_not_write(self) -> None:
        code, output = self.snapshot()
        self.assertEqual(code, 0, output)
        self.assertFalse((self.archive / "releases" / "2.9.1").exists())
        self.assertIn("dry_run", output)

    def test_snapshot_and_verify(self) -> None:
        code, output = self.snapshot("--apply", "--channel", "stable")
        self.assertEqual(code, 0, output)
        target = self.archive / "releases" / "2.9.1"
        self.assertTrue((target / "checksums.sha256").is_file())
        self.assertTrue((target / "build-info.json").is_file())
        self.assertFalse((target / "ark-kb-812d1f.bundle").exists())
        bundles = json.loads((target / "bundles.json").read_text(encoding="utf-8"))
        self.assertEqual(bundles["bundles"][0]["name"], "ark-kb")
        self.assertEqual(bundles["bundles"][0]["sha256"], "a" * 64)
        self.assertTrue((self.archive / "channels" / "stable.json").is_file())
        self.assertEqual(ar.verify_version(self.archive, "2.9.1"), [])

    def test_checksum_tamper_detected(self) -> None:
        self.snapshot("--apply")
        target = self.archive / "releases" / "2.9.1" / "index.md"
        target.write_text("tampered\n", encoding="utf-8")
        errors = ar.verify_version(self.archive, "2.9.1")
        self.assertTrue(any("checksum mismatch" in item for item in errors), errors)

    def test_version_mismatch_rejected(self) -> None:
        write(self.rel / "index.json", json.dumps({"version": "2.9.0"}))
        code, output = self.snapshot("--apply")
        self.assertEqual(code, 2)
        self.assertIn("version", output)

    def test_oversized_file_rejected(self) -> None:
        write(self.rel / "big.md", "x" * (ar.MAX_FILE_BYTES + 1))
        code, output = self.snapshot("--apply")
        self.assertEqual(code, 2)
        self.assertIn("too large", output)

    def test_restore(self) -> None:
        self.snapshot("--apply")
        out = self.base / "restored"
        code, output = self.run_main(
            [
                "restore",
                "--archive-repo",
                str(self.archive),
                "--version",
                "2.9.1",
                "--out",
                str(out),
            ]
        )
        self.assertEqual(code, 0, output)
        self.assertTrue((out / "index.json").is_file())
        self.assertTrue((out / "checksums.sha256").is_file())


if __name__ == "__main__":
    unittest.main()