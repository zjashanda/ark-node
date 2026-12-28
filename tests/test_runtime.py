"""统一运行时契约单元测试（标准库 unittest）。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from ark_node import runtime


class RuntimeContractTests(unittest.TestCase):
    def test_runtime_root_uses_current_linux_home(self) -> None:
        with mock.patch.object(runtime.util, "is_windows", return_value=False), mock.patch.dict(
            os.environ, {"HOME": "/home/administrator"}, clear=False
        ):
            self.assertEqual(
                runtime.runtime_root(),
                Path("/home/administrator/workspace/runtime").resolve(),
            )

    def test_explicit_runtime_root_wins(self) -> None:
        with mock.patch.object(runtime.util, "is_windows", return_value=False), mock.patch.dict(
            os.environ, {"HOME": "/home/administrator", "ARK_RUNTIME_ROOT": "/srv/ark-runtime"}, clear=False
        ):
            self.assertEqual(
                runtime.runtime_root(),
                Path("/srv/ark-runtime").resolve(),
            )

    def test_runtime_pythonpath_exposes_ark_node_and_sibling_lstest(self) -> None:
        value = runtime._runtime_pythonpath()
        parts = value.split(__import__("os").pathsep)
        self.assertIn(str(runtime.util.repo_root()), parts)
        sibling = runtime.util.repo_root().parent / "lstest"
        if sibling.is_dir():
            self.assertIn(str(sibling.parent), parts)

    def test_version_tuple_parses_plain_and_prerelease_versions(self) -> None:
        self.assertEqual(runtime._version_tuple("3.10.11"), (3, 10, 11))
        self.assertEqual(runtime._version_tuple("3.10.0rc2"), (3, 10, 0))
        self.assertEqual(runtime._version_tuple("Python 3.11.9"), (3, 11, 9))
        self.assertEqual(runtime._version_tuple("not-a-version"), (0, 0, 0))

    def test_select_platform_requires_complete_entry(self) -> None:
        manifest = {"platforms": {"windows-x86_64": {"python_version": "3.10.11"}}}
        key, entry = runtime.select_platform(manifest, "windows-x86_64")
        self.assertEqual(key, "windows-x86_64")
        self.assertEqual(entry["python_version"], "3.10.11")
        with self.assertRaises(runtime.ArkRuntimeError) as caught:
            runtime.select_platform(manifest, "linux-x86_64")
        self.assertEqual(caught.exception.code, runtime.CODE_UNAVAILABLE)

    def test_safe_zip_rejects_parent_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "unsafe.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(runtime.ArkRuntimeError) as caught:
                runtime._safe_extract_zip(archive, Path(tmp) / "out")
            self.assertEqual(caught.exception.code, runtime.CODE_ARTIFACT)
            self.assertFalse((Path(tmp) / "escape.txt").exists())

    def test_safe_tar_allows_internal_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "runtime.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                payload = b"python-binary"
                info = tarfile.TarInfo("python/bin/python3.11")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
                link = tarfile.TarInfo("python/bin/python3")
                link.type = tarfile.SYMTYPE
                link.linkname = "python3.11"
                tf.addfile(link)
            out = Path(tmp) / "out"
            try:
                runtime._safe_extract_tar(archive, out)
            except OSError as exc:
                self.skipTest(f"platform cannot create symlink: {exc}")
            self.assertTrue((out / "python/bin/python3").is_symlink())
            self.assertEqual((out / "python/bin/python3").read_bytes(), b"python-binary")

    def test_safe_tar_rejects_escaping_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "unsafe.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                link = tarfile.TarInfo("python/bin/python3")
                link.type = tarfile.SYMTYPE
                link.linkname = "../../../escape"
                tf.addfile(link)
            with self.assertRaises(runtime.ArkRuntimeError) as caught:
                runtime._safe_extract_tar(archive, Path(tmp) / "out")
            self.assertEqual(caught.exception.code, runtime.CODE_ARTIFACT)

    def test_safe_tar_rejects_hardlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "hardlink.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                info = tarfile.TarInfo("python/bin/python3.11")
                info.size = 1
                tf.addfile(info, io.BytesIO(b"x"))
                link = tarfile.TarInfo("python/bin/python3")
                link.type = tarfile.LNKTYPE
                link.linkname = "python/bin/python3.11"
                tf.addfile(link)
            with self.assertRaises(runtime.ArkRuntimeError) as caught:
                runtime._safe_extract_tar(archive, Path(tmp) / "out")
            self.assertEqual(caught.exception.code, runtime.CODE_ARTIFACT)

    def test_check_rejects_runtime_version_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
            manifest = {
                "runtime_version": "runtime-new",
                "requirements": {"path": str(requirements), "sha256": digest},
            }
            current = {
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-old",
                "venv_python": sys.executable,
                "requirements_sha256": digest,
            }
            (root / "current.json").write_text(json.dumps(current), encoding="utf-8")
            result = runtime._check_runtime(
                root, manifest, str(root), str(requirements), skip_pip=True,
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], runtime.CODE_LOCK)

    def test_check_accepts_matching_current_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"ARK_TTS_REQUIRED": "0"}, clear=False
        ):
            root = Path(tmp)
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
            manifest = {
                "runtime_version": "runtime-current",
                "requirements": {"path": str(requirements), "sha256": digest},
            }
            current = {
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-current",
                "venv_python": sys.executable,
                "requirements_sha256": digest,
            }
            (root / "current.json").write_text(json.dumps(current), encoding="utf-8")
            result = runtime._check_runtime(
                root, manifest, str(root), str(requirements), skip_pip=True,
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["code"], "OK")

    def _pip_check_fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        requirements = root / "runtime.lock"
        requirements.write_text("", encoding="ascii")
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        manifest = {
            "runtime_version": "runtime-current",
            "requirements": {"path": str(requirements), "sha256": digest},
        }
        current = {
            "schema": runtime.SCHEMA_CURRENT,
            "runtime_version": "runtime-current",
            "venv_python": sys.executable,
            "requirements_sha256": digest,
        }
        (root / "current.json").write_text(json.dumps(current), encoding="utf-8")
        return root, manifest, requirements

    def test_check_reports_pip_check_ok(self) -> None:
        root, manifest, requirements = self._pip_check_fixture()
        calls: list[list[str]] = []

        def fake_run(python, args, timeout=60.0, cwd=None, env=None):
            calls.append(list(args))
            if args == ["--version"]:
                return 0, "Python 3.10.11", ""
            return 0, "", ""

        with mock.patch.object(runtime, "_run_python", side_effect=fake_run), mock.patch.dict(
            os.environ, {"ARK_TTS_REQUIRED": "0"}, clear=False
        ):
            result = runtime._check_runtime(root, manifest, str(root), str(requirements))
        self.assertIn(["-m", "pip", "check"], calls)
        self.assertEqual(result["pip_check"], "OK")
        self.assertTrue(result["ok"], result)

    def test_check_reports_pip_check_failed(self) -> None:
        root, manifest, requirements = self._pip_check_fixture()

        def fake_run(python, args, timeout=60.0, cwd=None, env=None):
            if args == ["--version"]:
                return 0, "Python 3.10.11", ""
            if args == ["-m", "pip", "check"]:
                return 1, "broken", ""
            return 0, "", ""

        with mock.patch.object(runtime, "_run_python", side_effect=fake_run), mock.patch.dict(
            os.environ, {"ARK_TTS_REQUIRED": "0"}, clear=False
        ):
            result = runtime._check_runtime(root, manifest, str(root), str(requirements))
        self.assertEqual(result["pip_check"], "FAILED")
        self.assertFalse(result["ok"], result)

    def test_check_reports_pip_check_not_checked_when_skipped(self) -> None:
        root, manifest, requirements = self._pip_check_fixture()
        with mock.patch.object(
            runtime, "_run_python", return_value=(0, "Python 3.10.11", "")
        ), mock.patch.dict(os.environ, {"ARK_TTS_REQUIRED": "0"}, clear=False):
            result = runtime._check_runtime(
                root, manifest, str(root), str(requirements), skip_pip=True
            )
        self.assertEqual(result["pip_check"], "NA-PIP-NOT-CHECKED")

    def _run_check_with_venv_base(self, home_dir, current_python_dir):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        requirements = root / "runtime.lock"
        requirements.write_text("", encoding="ascii")
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        home_dir.mkdir(parents=True, exist_ok=True)
        current_python_dir.mkdir(parents=True, exist_ok=True)
        venv = root / "venvs" / "noahsark"
        venv.mkdir(parents=True, exist_ok=True)
        (venv / "pyvenv.cfg").write_text("home = %s\n" % home_dir, encoding="utf-8")
        manifest = {
            "runtime_version": "runtime-current",
            "requirements": {"path": str(requirements), "sha256": digest},
        }
        current = {
            "schema": runtime.SCHEMA_CURRENT,
            "runtime_version": "runtime-current",
            "venv": str(venv),
            "venv_python": sys.executable,
            "python_exe": str(current_python_dir / "python.exe"),
            "requirements_sha256": digest,
        }
        (root / "current.json").write_text(json.dumps(current), encoding="utf-8")
        with mock.patch.dict(os.environ, {"ARK_TTS_REQUIRED": "0"}, clear=False):
            return runtime._check_runtime(
                root, manifest, str(root), str(requirements), skip_pip=True,
            )

    def test_check_warns_when_venv_base_differs_from_current_python(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / "python"
        result = self._run_check_with_venv_base(base / "r2", base / "r3")
        self.assertTrue(result["ok"], result)
        warnings = [w for w in result["warnings"] if w["code"] == "RUNTIME_BASE_MISMATCH"]
        self.assertEqual(len(warnings), 1, result["warnings"])
        self.assertIn("r3", warnings[0]["detail"])

    def test_check_has_no_base_warning_when_venv_matches_current_python(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / "python"
        result = self._run_check_with_venv_base(base / "r3", base / "r3")
        self.assertTrue(result["ok"], result)
        codes = [w["code"] for w in result["warnings"]]
        self.assertNotIn("RUNTIME_BASE_MISMATCH", codes)

    def test_tts_status_accepts_configured_package_and_env_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "index_tts.json"
            config.write_text(
                json.dumps({"base_url": "https://tts.example.invalid", "token": ""}),
                encoding="utf-8",
            )
            with mock.patch.object(runtime, "_tts_candidates", return_value=[config]), \
                    mock.patch.object(runtime, "_tts_package_config", return_value=config), \
                    mock.patch.dict(os.environ, {"LSTTS_TTS_TOKEN": "test-token"}, clear=False):
                status = runtime._tts_status({"venv": str(Path(tmp) / "venv")})
            self.assertTrue(status["ok"], status)
            self.assertEqual(status["token"], "configured")
            self.assertEqual(status["endpoint"], "configured")
            self.assertEqual(status["problems"], [])

    def test_tts_status_blocks_empty_template_and_missing_package_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "index_tts.json"
            config.write_text(
                json.dumps({"base_url": "", "token": "", "request_timeout": 10}),
                encoding="utf-8",
            )
            with mock.patch.object(runtime, "_tts_candidates", return_value=[config]), \
                    mock.patch.object(runtime, "_tts_package_config", return_value=None), \
                    mock.patch.dict(os.environ, {"LSTTS_TTS_TOKEN": ""}, clear=False):
                status = runtime._tts_status({"venv": str(Path(tmp) / "venv")})
            self.assertFalse(status["ok"])
            self.assertIn("lstts_core/references/index_tts.json", status["problems"])
            self.assertIn("tts_base_url", status["problems"])
            self.assertIn("tts_token", status["problems"])

    def test_check_blocks_when_tts_required_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
            manifest = {
                "runtime_version": "runtime-current",
                "requirements": {"path": str(requirements), "sha256": digest},
            }
            current = {
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-current",
                "venv_python": sys.executable,
                "requirements_sha256": digest,
            }
            (root / "current.json").write_text(json.dumps(current), encoding="utf-8")
            missing = {
                "required": True,
                "ok": False,
                "problems": ["tts_token"],
            }
            with mock.patch.object(runtime, "_tts_status", return_value=missing):
                result = runtime._check_runtime(
                    root, manifest, str(root), str(requirements), skip_pip=True,
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], runtime.CODE_CONFIG)


    def test_layout_marker_rejects_missing_or_incomplete_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runtime"
            root.mkdir()
            (root / "wheelhouse").mkdir()
            artifact = "a" * 64
            runtime._write_layout_marker(root, artifact, "runtime-x")
            self.assertTrue(runtime._layout_complete(root, artifact, "runtime-x"))
            self.assertFalse(runtime._layout_complete(root, "b" * 64, "runtime-x"))
            self.assertFalse(runtime._layout_complete(root, artifact, "runtime-y"))
            (root / "wheelhouse").rmdir()
            self.assertFalse(runtime._layout_complete(root, artifact, "runtime-x"))

    def test_layout_marker_missing_invalidates_half_built_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runtime"
            root.mkdir()
            self.assertFalse(runtime._layout_complete(root, "a" * 64, "runtime-x"))

    def test_install_requirements_forces_no_index_with_wheelhouse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheelhouse = root / "wheelhouse"
            wheelhouse.mkdir()
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            calls = []

            def fake(*args, **kwargs):
                calls.append(args[1])
                return 0, "", ""

            with mock.patch.object(runtime, "_run_python", side_effect=fake):
                runtime._install_requirements(
                    Path("python"), requirements, offline=False, find_links=wheelhouse,
                )
            self.assertIn("--find-links", calls[0])
            self.assertIn("--no-index", calls[0])

    def test_install_requirements_allows_index_without_wheelhouse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            calls = []

            def fake(*args, **kwargs):
                calls.append(args[1])
                return 0, "", ""

            with mock.patch.object(runtime, "_run_python", side_effect=fake):
                runtime._install_requirements(
                    Path("python"), requirements, offline=False, find_links=None,
                )
            self.assertNotIn("--no-index", calls[0])

    def test_bootstrap_does_not_reuse_incomplete_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            requirements = root / "runtime.lock"
            requirements.write_text("", encoding="ascii")
            digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
            artifact_sha = "a" * 64
            manifest = {
                "schema": runtime.SCHEMA_LOCK,
                "runtime_version": "runtime-x",
                "requirements": {"path": str(requirements), "sha256": digest},
                "platforms": {
                    "windows-x86_64": {
                        "python_version": "3.10.11",
                        "artifact": {
                            "uri": "https://example.invalid/runtime.zip",
                            "sha256": artifact_sha,
                            "bytes": 1,
                        },
                        "python_rel": "python.exe",
                    }
                },
            }
            manifest_path = root / "runtime.lock.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (root / "current.json").write_text(json.dumps({
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-x",
                "venv_python": sys.executable,
                "requirements_sha256": digest,
                "source": "portable",
            }), encoding="utf-8")
            with mock.patch.object(runtime, "_check_runtime", return_value={"ok": True}), \
                    mock.patch.object(runtime, "_layout_complete", return_value=False):
                with self.assertRaises(runtime.ArkRuntimeError) as caught:
                    runtime.bootstrap(source=str(manifest_path), root=root, offline=True)
            self.assertEqual(caught.exception.code, runtime.CODE_UNAVAILABLE)

    def test_evidence_matches_current_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "current.json").write_text(json.dumps({
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-evidence",
                "venv_python": sys.executable,
                "venv": sys.prefix,
                "source": "portable",
                "platform": "windows-x86_64",
            }), encoding="utf-8")
            result = runtime.evidence(root, verify_imports=False)
        self.assertTrue(result["ok"], result["blockers"])
        self.assertTrue(result["interpreter"]["matches_current"])
        self.assertEqual(result["runtime"]["runtime_version"], "runtime-evidence")

    def test_evidence_blocks_system_python_without_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = runtime.evidence(Path(tmp), verify_imports=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], runtime.CODE_ENV)
        self.assertEqual(result["interpreter"]["current_python"], "NA-RUNTIME-NOT-READY")

    def test_evidence_blocks_other_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "current.json").write_text(json.dumps({
                "schema": runtime.SCHEMA_CURRENT,
                "runtime_version": "runtime-other",
                "venv_python": str(root / "missing" / "python.exe"),
                "venv": str(root / "missing"),
            }), encoding="utf-8")
            result = runtime.evidence(root, verify_imports=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], runtime.CODE_ENV)
        self.assertFalse(result["interpreter"]["matches_current"])

    def test_lock_path_finds_manifest_beside_runtime_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            run_root = workspace / "runtime"
            run_root.mkdir(parents=True)
            lock = workspace / "runtime.lock.json"
            lock.write_text("{}", encoding="utf-8")
            with mock.patch.object(runtime, "runtime_root", return_value=run_root), \
                    mock.patch.object(runtime.util, "workspace_root", return_value=workspace), \
                    mock.patch.object(runtime.util, "repo_root", return_value=workspace / "repos" / "ark-node"), \
                    mock.patch.object(Path, "cwd", return_value=Path(tmp) / "elsewhere"):
                self.assertEqual(runtime.lock_path(), lock.resolve())


class RuntimeUrlLockTests(unittest.TestCase):
    def _serve(self, root: Path):
        import threading
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

        class _Quiet(SimpleHTTPRequestHandler):
            def log_message(self, *args, **kwargs):
                return

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), lambda *a, **k: _Quiet(*a, directory=str(root), **k)
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_port}/runtime"

    def test_load_manifest_accepts_http_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            (serving / "runtime").mkdir(parents=True)
            req = b"openpyxl==3.1.5\n"
            (serving / "runtime" / "requirements-runtime.lock").write_bytes(req)
            manifest = {
                "schema": runtime.SCHEMA_LOCK,
                "runtime_version": "runtime-test",
                "requirements": {
                    "path": "requirements-runtime.lock",
                    "sha256": hashlib.sha256(req).hexdigest(),
                    "bytes": len(req),
                },
                "platforms": {},
            }
            (serving / "runtime" / "runtime.lock.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            server, base = self._serve(serving)
            try:
                loaded, resolved_base, source, lock_sha = runtime.load_manifest(f"{base}/runtime.lock.json")
                self.assertEqual(loaded["runtime_version"], "runtime-test")
                self.assertTrue(resolved_base.startswith("http://127.0.0.1:"))
                self.assertEqual(source, f"{base}/runtime.lock.json")
                local = runtime._requirements_path(
                    loaded, resolved_base, None, root=Path(tmp) / "rt"
                )
                self.assertTrue(local.is_file())
                self.assertEqual(local.read_bytes(), req)
            finally:
                server.shutdown()

    def test_venv_home_parses_pyvenv_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            venv = Path(tmp) / "venv"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text(
                "home = C:\\Python310\\python.exe\ninclude-system-site-packages = false\n",
                encoding="utf-8",
            )
            self.assertEqual(runtime._venv_home(str(venv)), Path("C:\\Python310\\python.exe"))
            self.assertIsNone(runtime._venv_home(str(Path(tmp) / "missing")))

    def test_requirements_path_keeps_local_relative_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "requirements").mkdir()
            target = base / "requirements" / "runtime.lock"
            target.write_text("x==1\n", encoding="utf-8")
            manifest = {"requirements": {"path": "requirements/runtime.lock"}}
            resolved = runtime._requirements_path(manifest, str(base) + "/", None)
            self.assertEqual(resolved.resolve(), target.resolve())


if __name__ == "__main__":
    unittest.main()

class PersistManifestTests(unittest.TestCase):
    def test_persist_manifest_writes_lock_and_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "runtime"
            src = Path(tmp) / "req.lock"
            src.write_text("pygame==1\n", encoding="utf-8")
            manifest = {
                "schema": "ark.runtime.lock.v1",
                "requirements": {"path": "requirements/runtime.lock", "sha256": "x", "bytes": 10},
            }
            written = runtime.persist_manifest(run_root, manifest, src)
            self.assertEqual(written, run_root / "runtime.lock.json")
            data = json.loads(written.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "ark.runtime.lock.v1")
            copied = run_root / "requirements" / "runtime.lock"
            self.assertTrue(copied.is_file())
            self.assertEqual(copied.read_text(encoding="utf-8"), "pygame==1\n")

    def test_persist_manifest_skips_absolute_requirements_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "runtime"
            src = Path(tmp) / "req.lock"
            src.write_text("x==1\n", encoding="utf-8")
            manifest = {"schema": "ark.runtime.lock.v1", "requirements": {"path": str(src)}}
            runtime.persist_manifest(run_root, manifest, src)
            self.assertTrue((run_root / "runtime.lock.json").is_file())

class LauncherBootstrapTests(unittest.TestCase):
    """Fresh nodes must be able to bootstrap through the launchers themselves."""

    def setUp(self) -> None:
        self.bin_dir = Path(runtime.__file__).resolve().parent.parent / "bin"

    def test_posix_launcher_routes_bootstrap_before_runtime_exists(self) -> None:
        text = (self.bin_dir / "ark-node").read_text(encoding="utf-8")
        self.assertIn("runtime bootstrap must run before any runtime exists", text)

    def test_posix_python_launcher_routes_bootstrap(self) -> None:
        text = (self.bin_dir / "ark-python.sh").read_text(encoding="utf-8")
        self.assertIn("runtime bootstrap must be reachable before any runtime exists", text)

    def test_windows_python_launcher_routes_bootstrap(self) -> None:
        text = (self.bin_dir / "ark-python.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("runtime bootstrap must be reachable before any runtime exists", text)
