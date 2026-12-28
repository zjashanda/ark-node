"""统一执行环境：便携 Python、隔离 venv、依赖锁和运行时指针。

设计边界
--------
* ``ark-node env`` 只同步环境变量；本模块只管理 Python 运行时和依赖。
* 默认不信任系统 Python。系统 Python 只有在显式 ``source=system`` 且版本、
  依赖校验都通过时才可使用。
* ``current.json`` 只是一个原子指针。升级和回滚只切换指针，不覆盖旧运行时。
* 所有下载先校验 bytes 和 SHA-256，再解压；任何失败都 fail-closed。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from urllib.parse import urljoin
import zipfile
from pathlib import Path
from typing import Any, Optional

from . import identity, util

SCHEMA_LOCK = "ark.runtime.lock.v1"
SCHEMA_CURRENT = "ark.runtime.current.v1"
SCHEMA_CHECK = "ark.runtime-check.v1"
SCHEMA_LAYOUT = "ark.runtime.layout.v1"
SCHEMA_EVIDENCE = "ark.runtime.evidence.v1"
SCHEMA_INDEX_LOCK = "ark.runtime.index-lock.v1"
SCHEMA_INDEX_SNAPSHOT = "ark.index-snapshot.v1"
SCHEMA_CLIENT_FRESHNESS = "ark.client-freshness.v1"
MIN_PYTHON = "3.10.0"
LAYOUT_MARKER = ".ark-runtime-layout.json"

CODE_UPGRADE = "RUNTIME_UPGRADE_REQUIRED"
CODE_UNAVAILABLE = "BLOCKED_RUNTIME_UNAVAILABLE"
CODE_LOCK = "RUNTIME_LOCK_MISMATCH"
CODE_VERIFY = "RUNTIME_VERIFY_FAILED"
CODE_ARTIFACT = "RUNTIME_ARTIFACT_SHA_MISMATCH"
CODE_DEPENDENCY = "RUNTIME_DEPENDENCY_MISSING"
CODE_CONFIG = "BLOCKED_CONFIG_MISSING"
CODE_ENV = "BLOCKED_RUNTIME_ENV"
CODE_CLIENT_STALE = "BLOCKED_CLIENT_STALE"
REQUIRED_IMPORTS = ("ark_node", "lstts_core", "oss2", "serial", "openpyxl", "paramiko", "xlrd")
REQUIRED_IMPORTS_WINDOWS_ONLY = ("pygame",)


def _required_imports() -> tuple[str, ...]:
    """平台感知的必需导入：pygame 仅 Windows 需要（Linux 播放走 aplay，不需要 pygame）。"""
    names = list(REQUIRED_IMPORTS)
    if platform.system() == "Windows":
        names.extend(REQUIRED_IMPORTS_WINDOWS_ONLY)
    return tuple(names)


class ArkRuntimeError(RuntimeError):
    def __init__(self, code: str, detail: str, stage: str = "runtime") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.stage = stage

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "stage": self.stage, "detail": self.detail}


def _home() -> Path:
    return Path(os.environ.get("HOME") or str(Path.home())).expanduser()


def _tts_package_config(current: dict[str, Any]) -> Optional[Path]:
    """返回运行时 venv 中 lstts_core 包内的 index_tts.json。"""
    venv = Path(str(current.get("venv") or "")).expanduser() if current.get("venv") else None
    if not venv:
        return None
    site_dirs = [venv / "Lib" / "site-packages"]
    site_dirs.extend(sorted((venv / "lib").glob("python*/site-packages")))
    for site in site_dirs:
        for relative in (("lstts_core", "references", "index_tts.json"),
                         ("references", "index_tts.json")):
            candidate = site.joinpath(*relative)
            if candidate.is_file():
                return candidate.resolve()
    candidate = venv / "references" / "index_tts.json"
    if candidate.is_file():
        return candidate.resolve()
    return None


def _tts_candidates(current: dict[str, Any]) -> list[Path]:
    values: list[Path] = []
    for name in ("ARK_TTS_CONFIG", "LSTEST_TTS_CONFIG"):
        raw = os.environ.get(name)
        if raw:
            values.append(Path(raw).expanduser())
    appdata = os.environ.get("APPDATA")
    if appdata:
        values.append(Path(appdata) / "ark" / "tts.json")
    values.extend([
        Path.home() / ".lstest" / "tts.json",
        _home() / ".config" / "ark" / "tts.json",
        _home() / ".lstest" / "tts.json",
    ])
    venv = Path(str(current.get("venv") or "")).expanduser() if current.get("venv") else None
    if venv:
        site_dirs = [venv / "Lib" / "site-packages"]
        site_dirs.extend(sorted((venv / "lib").glob("python*/site-packages")))
        for site in site_dirs:
            values.extend([
                site / "lstts_core" / "references" / "index_tts.json",
                site / "references" / "index_tts.json",
                site.parent / "references" / "index_tts.json",
            ])
        values.append(venv / "references" / "index_tts.json")
    unique: list[Path] = []
    for value in values:
        resolved = value.resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def _tts_status(current: dict[str, Any]) -> dict[str, Any]:
    package_config = _tts_package_config(current)
    checked: list[str] = []
    payload: dict[str, Any] = {}
    selected = ""
    for candidate in _tts_candidates(current):
        checked.append(str(candidate))
        if not candidate.is_file():
            continue
        try:
            value = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value:
            payload.update(value)
            selected = str(candidate)
        if isinstance(value, dict) and (value.get("base_url") or value.get("token")):
            break
    base_url = str(
        os.environ.get("LSTEST_TTS_URL") or os.environ.get("ARK_TTS_BASE_URL")
        or payload.get("base_url") or ""
    ).strip()
    token = str(
        os.environ.get("LSTTS_TTS_TOKEN") or os.environ.get("LSTEST_TTS_TOKEN")
        or payload.get("token") or ""
    ).strip()
    required = str(os.environ.get("ARK_TTS_REQUIRED", "1")).strip().lower() not in (
        "0", "false", "no", "off")
    problems: list[str] = []
    if package_config is None:
        problems.append("lstts_core/references/index_tts.json")
    if not base_url:
        problems.append("tts_base_url")
    if not token:
        problems.append("tts_token")
    return {
        "required": required,
        "endpoint": "configured" if base_url else "NA-TTS-ENDPOINT-NOT-FOUND",
        "config": selected or "NA-TTS-CONFIG-NOT-FOUND",
        "package_config": str(package_config) if package_config else "NA-TTS-PACKAGE-DATA-NOT-FOUND",
        "token": "configured" if token else "NA-TTS-TOKEN-NOT-FOUND",
        "ok": not problems,
        "problems": problems,
        "candidates_checked": checked,
    }


def _pointer_root(path: Path) -> Optional[Path]:
    if not path.is_file():
        return None
    try:
        payload = util.read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("runtime_root", "root"):
        value = str(payload.get(key) or "").strip()
        if value:
            return Path(value).expanduser().resolve()
    return path.parent.resolve()


def _workspace_runtime_candidates() -> list[Path]:
    values: list[Path] = []
    explicit = os.environ.get("ARK_WORKSPACE_ROOT")
    if explicit:
        values.append(Path(explicit).expanduser() / "runtime")
    roots = [Path.cwd(), *Path.cwd().parents, util.repo_root(), *util.repo_root().parents]
    for root in roots:
        values.append(root / "runtime")
    values.append(_home() / "workspace" / "runtime")
    unique: list[Path] = []
    for value in values:
        resolved = value.expanduser().resolve()
        if resolved not in unique:
            unique.append(resolved)
    return unique


def runtime_root(value: Optional[str] = None) -> Path:
    """Resolve the runtime root without assuming a fixed user path.

    Order: explicit argument or ARK_RUNTIME_ROOT, current pointer, workspace
    runtime with current.json, legacy paths, then the home workspace default.
    The ark-python entry point stays stable; only the root discovery changes.
    """
    raw = value or os.environ.get("ARK_RUNTIME_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    pointer_values = [os.environ.get("ARK_RUNTIME_CURRENT")]
    pointer_values.extend([
        str(util.home_dir() / "runtime-current.json"),
        str(_home() / ".config" / "ark" / "runtime-current.json"),
    ])
    for item in pointer_values:
        if not item:
            continue
        root = _pointer_root(Path(item).expanduser())
        if root is not None:
            return root
    workspace = _workspace_runtime_candidates()
    for candidate in workspace:
        if (candidate / "current.json").is_file():
            return candidate
    if util.is_windows():
        legacy = Path(r"D:\zhsh\workspace\runtime")
        if (legacy / "current.json").is_file():
            return legacy.expanduser().resolve()
    explicit_root = os.environ.get("ARK_WORKSPACE_ROOT")
    if explicit_root:
        return (Path(explicit_root).expanduser() / "runtime").resolve()
    return (_home() / "workspace" / "runtime").resolve()


def _lock_candidates(value: Optional[str] = None) -> list[Path]:
    if value:
        return [Path(value).expanduser()]
    env = os.environ.get("ARK_RUNTIME_LOCK")
    if env:
        return [Path(env).expanduser()]
    repo = util.repo_root()
    roots: list[Path] = []
    for base in [Path.cwd(), *Path.cwd().parents, repo, *repo.parents]:
        candidate = base / "runtime.lock.json"
        if candidate not in roots:
            roots.append(candidate)
    # The runtime root and workspace root stay valid no matter which directory
    # the agent happens to start in (platform runs use a per-task workdir).
    try:
        run_root = runtime_root()
        for candidate in (run_root.parent / "runtime.lock.json",
                          run_root / "runtime.lock.json"):
            if candidate not in roots:
                roots.append(candidate)
    except OSError:
        pass
    try:
        workspace = util.workspace_root()
        for candidate in (workspace / "runtime.lock.json",
                          workspace / "runtime" / "runtime.lock.json"):
            if candidate not in roots:
                roots.append(candidate)
    except OSError:
        pass
    return roots


def lock_path(value: Optional[str] = None) -> Path:
    for candidate in _lock_candidates(value):
        if candidate.is_file():
            return candidate.resolve()
    return _lock_candidates(None)[0].resolve()


def _read_json_source(source: str | Path, timeout: float = 30.0) -> tuple[dict[str, Any], str, str]:
    text = str(source)
    if text.startswith(("http://", "https://")):
        try:
            with urllib.request.urlopen(urllib.request.Request(text, headers={"Cache-Control": "no-cache"}), timeout=timeout) as response:
                data = response.read()
        except Exception as exc:  # noqa: BLE001
            raise ArkRuntimeError(CODE_UNAVAILABLE, f"读取运行时清单失败：{text}: {exc}", "manifest") from exc
        base = text.rsplit("/", 1)[0] + "/"
    else:
        path = Path(text).expanduser().resolve()
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ArkRuntimeError(CODE_UNAVAILABLE, f"读取运行时清单失败：{path}: {exc}", "manifest") from exc
        base = str(path.parent) + "/"
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArkRuntimeError(CODE_VERIFY, f"运行时清单不是有效 JSON：{source}: {exc}", "manifest") from exc
    if not isinstance(payload, dict):
        raise ArkRuntimeError(CODE_VERIFY, "运行时清单必须是 JSON 对象", "manifest")
    return payload, base, hashlib.sha256(data).hexdigest()


def load_manifest(source: Optional[str] = None, timeout: float = 30.0) -> tuple[dict[str, Any], str, str, str]:
    """加载 runtime.lock.json，返回 (manifest, base, source, lock_sha256)。支持 http(s) URL。"""
    text = str(source or "").strip()
    if text.startswith(("http://", "https://")):
        manifest, base, lock_sha = _read_json_source(text, timeout=timeout)
        source_text = text
    else:
        path = lock_path(source)
        manifest, base, lock_sha = _read_json_source(path, timeout=timeout)
        source_text = str(path)
    if manifest.get("schema") != SCHEMA_LOCK:
        raise ArkRuntimeError(CODE_VERIFY, f"运行时清单 schema 不是 {SCHEMA_LOCK}", "manifest")
    return manifest, base, source_text, lock_sha


def index_lock_report(index: Optional[dict[str, Any]], current: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Compare the local runtime pointer with index.runtime_lock.

    The index segment is optional for legacy indexes: absence is reported as
    legacy rather than a blocker, so old releases remain readable. When the
    segment exists, a mismatch is fail-closed with BLOCKED_CLIENT_STALE.
    """
    if not isinstance(index, dict):
        return {
            "schema": SCHEMA_INDEX_LOCK, "ok": True, "code": "LEGACY_INDEX_NO_RUNTIME_LOCK",
            "legacy": True, "problems": [], "blockers": [],
        }
    lock = index.get("runtime_lock")
    if not isinstance(lock, dict) or not lock:
        return {
            "schema": SCHEMA_INDEX_LOCK, "ok": True, "code": "LEGACY_INDEX_NO_RUNTIME_LOCK",
            "legacy": True, "problems": [], "blockers": [],
        }
    current = current if current is not None else read_current()
    problems: list[str] = []
    if not current:
        problems.append("current.json 不存在，不能证明客户端与 index runtime_lock 一致")
    else:
        expected_version = str(lock.get("runtime_version") or "").strip()
        expected_lock_sha = str(lock.get("sha256") or lock.get("lock_sha256") or "").strip().lower()
        expected_req_sha = str(lock.get("requirements_sha256") or "").strip().lower()
        if expected_version and current.get("runtime_version") != expected_version:
            problems.append(
                f"runtime_version current={current.get('runtime_version')} index={expected_version}"
            )
        if expected_lock_sha and str(current.get("lock_sha256") or "").lower() != expected_lock_sha:
            problems.append(
                f"lock_sha256 current={current.get('lock_sha256')} index={expected_lock_sha}"
            )
        if expected_req_sha and str(current.get("requirements_sha256") or "").lower() != expected_req_sha:
            problems.append(
                f"requirements_sha256 current={current.get('requirements_sha256')} index={expected_req_sha}"
            )
    blockers = [{"code": CODE_CLIENT_STALE, "detail": item} for item in problems]
    return {
        "schema": SCHEMA_INDEX_LOCK,
        "ok": not problems,
        "code": "OK" if not problems else CODE_CLIENT_STALE,
        "legacy": False,
        "index": {
            "runtime_version": lock.get("runtime_version"),
            "sha256": lock.get("sha256"),
            "lock_sha256": lock.get("lock_sha256"),
            "requirements_sha256": lock.get("requirements_sha256"),
        },
        "current": {
            "runtime_version": (current or {}).get("runtime_version"),
            "lock_sha256": (current or {}).get("lock_sha256"),
            "requirements_sha256": (current or {}).get("requirements_sha256"),
        },
        "problems": problems,
        "blockers": blockers,
    }


def state_root() -> Path:
    """Return the per-user ark state directory used for runner/index/session pointers."""
    return _home() / ".ark"


def index_snapshot_path() -> Path:
    return state_root() / "index-snapshot.json"


def load_index_source(source: str | Path, timeout: float = 30.0) -> tuple[dict[str, Any], str, str]:
    """Read an index.json plus its resolved source and raw sha256.

    Unlike :func:`load_manifest` this does not require ``ark.runtime.lock.v1``;
    index snapshots only need the runtime_lock and instruction-sync subsets.
    """
    payload, base, digest = _read_json_source(source, timeout=timeout)
    return payload, base, digest


def write_index_snapshot(index: dict[str, Any], source: str = "", index_sha256: str = "") -> Path:
    """Persist the freshness-relevant subset of an index atomically."""
    sync = index.get("agent_instruction_sync")
    if not isinstance(sync, dict):
        sync = {}
    subset = {
        "version": index.get("version"),
        "git": index.get("git") if isinstance(index.get("git"), dict) else {},
        "generated_at": index.get("generated_at"),
        "runtime_lock": index.get("runtime_lock") if isinstance(index.get("runtime_lock"), dict) else None,
        "agent_instruction_sync": {
            "requires_new_session_after_update": sync.get("requires_new_session_after_update"),
            "status": sync.get("status"),
        },
    }
    payload = {
        "schema": SCHEMA_INDEX_SNAPSHOT,
        "index": subset,
        "source": str(source or ""),
        "index_sha256": str(index_sha256 or ""),
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    path = index_snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".tmp-{os.getpid()}-{int(time.time() * 1000)}")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return path


def read_index_snapshot() -> dict[str, Any] | None:
    path = index_snapshot_path()
    if not path.is_file():
        return None
    try:
        payload = util.read_json(path)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def client_freshness(index: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Compare the local runtime pointer with the newest known index snapshot.

    ``index`` overrides the cached snapshot.  No network access happens here:
    callers that just fetched an index should pass it explicitly.
    """
    snapshot = None
    if index is None:
        snapshot = read_index_snapshot()
        candidate = (snapshot or {}).get("index")
        index = candidate if isinstance(candidate, dict) and candidate else None
    if not index:
        return {
            "schema": SCHEMA_CLIENT_FRESHNESS,
            "ok": True,
            "status": "UNKNOWN",
            "code": "NA-INDEX-SNAPSHOT",
            "legacy": True,
            "index_version": None,
            "index_git_commit": None,
            "saved_at": (snapshot or {}).get("saved_at"),
            "runtime_lock": index_lock_report(None),
            "problems": [],
            "blockers": [],
        }
    lock = index_lock_report(index)
    if lock.get("legacy"):
        status = "LEGACY"
    elif lock.get("ok"):
        status = "FRESH"
    else:
        status = "STALE"
    saved_at = None
    if snapshot is not None:
        saved_at = snapshot.get("saved_at")
    return {
        "schema": SCHEMA_CLIENT_FRESHNESS,
        "ok": bool(lock.get("ok", True)),
        "status": status,
        "code": lock.get("code"),
        "legacy": bool(lock.get("legacy")),
        "index_version": index.get("version"),
        "index_git_commit": (index.get("git") or {}).get("commit") if isinstance(index.get("git"), dict) else None,
        "saved_at": saved_at,
        "runtime_lock": lock,
        "problems": list(lock.get("problems") or []),
        "blockers": list(lock.get("blockers") or []),
    }


def platform_key() -> str:
    name = identity.detect_platform()
    machine = (platform.machine() or "").lower()
    if machine in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif machine in ("aarch64", "arm64"):
        arch = "aarch64"
    elif machine in ("x86", "i386", "i686"):
        arch = "x86"
    else:
        arch = machine or "unknown"
    return f"{name}-{arch}"


def select_platform(manifest: dict[str, Any], key: Optional[str] = None) -> tuple[str, dict[str, Any]]:
    wanted = key or platform_key()
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        raise ArkRuntimeError(CODE_UNAVAILABLE, "运行时清单缺少 platforms", "manifest")
    entry = platforms.get(wanted)
    if not isinstance(entry, dict):
        raise ArkRuntimeError(CODE_UNAVAILABLE, f"没有平台运行时：{wanted}", "manifest")
    return wanted, entry


def _version_tuple(text: str) -> tuple[int, int, int]:
    import re
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def _sha256_file(path: Path) -> str:
    return util.sha256_file(path)


def _layout_marker_path(root: Path) -> Path:
    return root / LAYOUT_MARKER


def _layout_complete(root: Path, artifact_sha: str, runtime_version: str) -> bool:
    """Return True only when the extracted runtime directory is the exact artifact."""
    marker = _layout_marker_path(root)
    if not root.is_dir() or not marker.is_file():
        return False
    try:
        payload = util.read_json(marker)
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_LAYOUT:
        return False
    if str(payload.get("artifact_sha256") or "").lower() != artifact_sha.lower():
        return False
    if str(payload.get("runtime_version") or "") != runtime_version:
        return False
    if bool(payload.get("wheelhouse")) and not (root / "wheelhouse").is_dir():
        return False
    return True


def _write_layout_marker(root: Path, artifact_sha: str, runtime_version: str) -> None:
    payload = {
        "schema": SCHEMA_LAYOUT,
        "runtime_version": runtime_version,
        "artifact_sha256": artifact_sha.lower(),
        "wheelhouse": (root / "wheelhouse").is_dir(),
    }
    util.atomic_write_json(_layout_marker_path(root), payload, 0o600)


def _current_path(root: Path) -> Path:
    return root / "current.json"


def read_current(root: Optional[Path] = None) -> dict[str, Any] | None:
    path = _current_path(root or runtime_root())
    if not path.is_file():
        return None
    try:
        payload = util.read_json(path)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _python_exe_from_current(current: dict[str, Any]) -> Path:
    raw = str(current.get("venv_python") or current.get("python_exe") or "").strip()
    return Path(raw).expanduser()


def evidence(root: Optional[Path] = None, *, verify_imports: bool = True) -> dict[str, Any]:
    """Record which interpreter actually runs the task and whether it is pinned.

    ``current.json`` is the only valid execution environment for platform tasks.
    This function is deliberately read-only: it never installs, switches or
    repairs anything.  It returns ``ok=False`` (code ``BLOCKED_RUNTIME_ENV``)
    when the running interpreter is a system Python or does not match the
    pointer, so the task gate can refuse to start device work.
    """
    run_root = root or runtime_root()
    current = read_current(run_root) or {}
    executable = Path(sys.executable).expanduser()
    try:
        executable_resolved = executable.resolve()
    except OSError:
        executable_resolved = executable
    current_python_text = str(current.get("venv_python") or current.get("python_exe") or "").strip()
    current_python = Path(current_python_text).expanduser() if current_python_text else None
    current_python_resolved = ""
    matches = False
    if current_python is not None:
        try:
            current_python_resolved = str(current_python.resolve())
            matches = executable_resolved == current_python.resolve()
        except OSError:
            current_python_resolved = str(current_python)
    venv_text = str(current.get("venv") or "").strip()
    venv_resolved = ""
    prefix_matches = False
    if venv_text:
        try:
            venv_resolved = str(Path(venv_text).expanduser().resolve())
            prefix_matches = Path(sys.prefix).expanduser().resolve() == Path(venv_text).expanduser().resolve()
        except OSError:
            venv_resolved = venv_text
    blockers: list[dict[str, str]] = []
    if not current:
        blockers.append({
            "code": CODE_ENV,
            "detail": f"current.json 不存在：{_current_path(run_root)}；先运行 ark-node runtime bootstrap",
        })
    elif current.get("schema") != SCHEMA_CURRENT:
        blockers.append({"code": CODE_ENV, "detail": "current.json schema 不正确"})
    if current and not (matches or prefix_matches):
        blockers.append({
            "code": CODE_ENV,
            "detail": f"当前解释器不是 current.json 指向的运行时：{executable_resolved}",
        })
    version_text = platform.python_version()
    if _version_tuple(version_text) < _version_tuple(MIN_PYTHON):
        blockers.append({"code": CODE_UPGRADE, "detail": f"Python {version_text} < {MIN_PYTHON}"})
    dependencies: dict[str, str] = {}
    if verify_imports:
        import importlib
        for name in _required_imports():
            try:
                importlib.import_module(name)
                dependencies[name] = "OK"
            except Exception as error:  # noqa: BLE001 - dependency probe is fail-closed
                dependencies[name] = f"MISSING:{type(error).__name__}"
        missing = sorted(name for name, state in dependencies.items() if not state.startswith("OK"))
        if missing:
            blockers.append({
                "code": CODE_DEPENDENCY,
                "detail": "关键依赖导入失败：" + ", ".join(missing),
            })
    return {
        "schema": SCHEMA_EVIDENCE,
        "ok": not blockers,
        "code": blockers[0]["code"] if blockers else "OK",
        "captured_at": util.now_display(),
        "interpreter": {
            "path": str(executable_resolved),
            "version": version_text,
            "sys_prefix": str(Path(sys.prefix).expanduser()),
            "current_python": current_python_resolved or "NA-RUNTIME-NOT-READY",
            "matches_current": bool(current and (matches or prefix_matches)),
        },
        "runtime": {
            "root": str(run_root),
            "current_json": str(_current_path(run_root)),
            "runtime_version": str(current.get("runtime_version") or "NA-RUNTIME-NOT-READY"),
            "platform": str(current.get("platform") or platform_key()),
            "arch": str(current.get("arch") or identity.detect_arch()),
            "source": str(current.get("source") or "NA-RUNTIME-NOT-READY"),
            "venv": venv_resolved or "NA-RUNTIME-NOT-READY",
            "lock_sha256": str(current.get("lock_sha256") or "NA-LOCK-SHA256"),
            "requirements_sha256": str(current.get("requirements_sha256") or "NA-REQUIREMENTS-SHA256"),
            "installed_at": str(current.get("installed_at") or "NA-INSTALLED-AT"),
        },
        "dependencies": dependencies,
        "blockers": blockers,
    }


def _requirements_path(manifest: dict[str, Any], base: str, override: Optional[str],
                       root: Optional[Path] = None) -> Path:
    """解析 requirements 文件；远程清单按 lock URL 基址解析并缓存到本地。"""
    if override:
        return Path(override).expanduser().resolve()
    req = manifest.get("requirements") or {}
    raw = str(req.get("path") or "requirements/runtime.lock").strip()
    if base.startswith(("http://", "https://")):
        url = urljoin(base, raw)
        expected_sha = str(req.get("sha256") or "").strip().lower()
        expected_bytes = req.get("bytes")
        name = Path(url.split("?", 1)[0]).name or "requirements-runtime.lock"
        cache = (root or runtime_root()) / "cache"
        target = cache / f"{expected_sha[:12] or 'unpinned'}-{name}"
        if target.is_file() and (not expected_sha or _sha256_file(target) == expected_sha):
            return target
        cache.mkdir(parents=True, exist_ok=True)
        return _download(
            url,
            target,
            int(expected_bytes) if expected_bytes else None,
            expected_sha,
            timeout=30.0,
        )
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    return (Path(base) / candidate).resolve()


def _venv_home(venv: Optional[str]) -> Optional[Path]:
    if not venv:
        return None
    cfg = Path(str(venv)).expanduser() / "pyvenv.cfg"
    if not cfg.is_file():
        return None
    try:
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip().lower() == "home":
                raw = value.strip()
                return Path(raw).expanduser() if raw else None
    except OSError:
        return None
    return None


def _runtime_pythonpath() -> str:
    """暴露 ark-node 和同仓 lstest，保证启动器不依赖当前工作目录。"""
    node_root = util.repo_root()
    parts = [str(node_root)]
    repo_parent = node_root.parent
    if (repo_parent / "lstest").is_dir():
        parts.append(str(repo_parent))
    inherited = os.environ.get("PYTHONPATH", "").strip()
    if inherited:
        parts.append(inherited)
    return os.pathsep.join(parts)


def _run_python(
    python: Path,
    args: list[str],
    timeout: float = 60.0,
    cwd: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
) -> tuple[int, str, str]:
    code, out, err = util.run_cmd(
        [str(python), *args],
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        env=env,
    )
    return code, out, err


def _check_runtime(root: Path, manifest: dict[str, Any], base: str, requirements_override: Optional[str] = None,
                   skip_pip: bool = False, tts_required: Optional[bool] = None) -> dict[str, Any]:
    blockers: list[dict[str, str]] = []
    current = read_current(root)
    if not current:
        return {
            "schema": SCHEMA_CHECK, "ok": False, "code": CODE_UNAVAILABLE,
            "runtime_version": manifest.get("runtime_version"),
            "python_version": "NA-PYTHON-NOT-READY", "source": "NA-RUNTIME-NOT-READY",
            "import_checks": "NA-IMPORT-NOT-CHECKED", "pip_check": "NA-PIP-NOT-CHECKED",
            "blockers": [{"code": CODE_UNAVAILABLE, "detail": "current.json 不存在"}],
        }
    expected_version = str(manifest.get("runtime_version") or "")
    if current.get("schema") != SCHEMA_CURRENT:
        blockers.append({"code": CODE_UNAVAILABLE, "detail": "current.json schema 不正确"})
    if expected_version and current.get("runtime_version") != expected_version:
        blockers.append({"code": CODE_LOCK, "detail": f"current runtime {current.get('runtime_version')} != lock {expected_version}"})
    python = _python_exe_from_current(current)
    if not python.is_file():
        blockers.append({"code": CODE_UNAVAILABLE, "detail": f"Python 不存在：{python}"})
    version_text = None
    if python.is_file():
        rc, out, err = _run_python(python, ["--version"], timeout=15)
        text = (out or err).strip()
        version_text = text.split()[-1] if text else None
        if rc != 0:
            blockers.append({"code": CODE_VERIFY, "detail": f"Python 自检失败：{util.redact(text)}"})
        elif _version_tuple(version_text or "") < _version_tuple(MIN_PYTHON):
            blockers.append({"code": CODE_UPGRADE, "detail": f"Python {version_text} < {MIN_PYTHON}"})
    req = _requirements_path(manifest, base, requirements_override, root)
    expected_req_sha = str((manifest.get("requirements") or {}).get("sha256") or "").strip().lower()
    if not req.is_file():
        blockers.append({"code": CODE_LOCK, "detail": f"依赖锁不存在：{req}"})
    else:
        actual_req_sha = _sha256_file(req)
        if expected_req_sha and actual_req_sha != expected_req_sha:
            blockers.append({"code": CODE_LOCK, "detail": "requirements/runtime.lock SHA-256 不匹配"})
        if current.get("requirements_sha256") and current["requirements_sha256"] != actual_req_sha:
            blockers.append({"code": CODE_LOCK, "detail": "current requirements SHA-256 与锁文件不一致"})
    pip_check = "NA-PIP-NOT-CHECKED"
    if python.is_file() and not skip_pip:
        rc, out, err = _run_python(python, ["-m", "pip", "check"], timeout=60)
        if rc != 0:
            pip_check = "FAILED"
            blockers.append({"code": CODE_LOCK, "detail": f"pip check 失败：{util.redact((out or err).strip())[:500]}"})
        else:
            pip_check = "OK"
    import_checks = "NA-IMPORT-NOT-CHECKED"
    dependency_checks: dict[str, str] = {}
    if python.is_file():
        import_code = "; ".join(f"import {name}" for name in _required_imports())
        if (util.repo_root().parent / "lstest").is_dir():
            import_code += "; import lstest.scripts"
        import_env = os.environ.copy()
        import_env["PYTHONPATH"] = _runtime_pythonpath()
        rc, out, err = _run_python(
            python,
            ["-c", import_code],
            timeout=30,
            cwd=util.repo_root(),
            env=import_env,
        )
        if rc != 0:
            import_checks = "FAILED"
            dependency_checks = {name: "UNKNOWN" for name in _required_imports()}
            blockers.append({
                "code": CODE_DEPENDENCY,
                "detail": f"运行时依赖导入失败：{util.redact((out or err).strip())[:500]}",
            })
        else:
            import_checks = "OK"
            dependency_checks = {name: "OK" for name in _required_imports()}
    tts = _tts_status(current)
    if tts_required is False and tts.get("required"):
        tts["required"] = False
    if tts["required"] and not tts["ok"]:
        blockers.append({
            "code": CODE_CONFIG,
            "detail": "TTS 配置缺失或不完整：" + ", ".join(tts["problems"]),
        })
    warnings: list[dict[str, str]] = []
    home = _venv_home(str(current.get("venv") or ""))
    base_python = str(current.get("python_exe") or "")
    base_dir = Path(base_python).expanduser().parent if base_python else python.parent
    if home is not None and python.is_file():
        try:
            same_base = home.resolve() == base_dir.resolve()
        except OSError:
            same_base = False
        if not same_base:
            warnings.append({
                "code": "RUNTIME_BASE_MISMATCH",
                "detail": (
                    f"venv base {home} != current python dir {base_dir}；"
                    "执行 runtime bootstrap --force 可重建到当前版本"
                ),
            })
    if not (tts["ok"] or tts["required"]):
        warnings.append({
            "code": "RUNTIME_TTS_NOT_CONFIGURED",
            "detail": "TTS 非必需模式下未发现运行时或配置",
        })
    source = str(current.get("source") or "portable")
    result = {
        "schema": SCHEMA_CHECK,
        "ok": not blockers,
        "code": blockers[0]["code"] if blockers else "OK",
        "runtime_version": current.get("runtime_version") or expected_version,
        "python_version": version_text or current.get("python_version") or "NA-PYTHON-VERSION",
        "platform": current.get("platform") or platform_key(),
        "arch": current.get("arch") or identity.detect_arch(),
        "venv": current.get("venv") or "NA-VENV-NOT-RECORDED",
        "python": str(python),
        "source": source,
        "lock_sha256": current.get("lock_sha256") or "NA-LOCK-SHA256",
        "requirements_sha256": current.get("requirements_sha256") or "NA-REQUIREMENTS-SHA256",
        "import_checks": import_checks,
        "pip_check": pip_check,
        "dependency_checks": dependency_checks,
        "tts": tts,
        "blockers": blockers,
        "warnings": warnings,
    }
    return result


def _download(uri: str, target: Path, expected_bytes: Optional[int], expected_sha: str,
              timeout: float = 60.0) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(urllib.request.Request(uri, headers={"Cache-Control": "no-cache"}), timeout=timeout) as response, target.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                total += len(chunk)
    except Exception as exc:  # noqa: BLE001
        target.unlink(missing_ok=True)
        raise ArkRuntimeError(CODE_UNAVAILABLE, f"下载运行时失败：{uri}: {exc}", "download") from exc
    if expected_bytes is not None and total != int(expected_bytes):
        target.unlink(missing_ok=True)
        raise ArkRuntimeError(CODE_ARTIFACT, f"运行时字节数 {total} != {expected_bytes}", "verify")
    actual = digest.hexdigest()
    if expected_sha and actual != expected_sha.lower():
        target.unlink(missing_ok=True)
        raise ArkRuntimeError(CODE_ARTIFACT, f"运行时 SHA-256 {actual} != {expected_sha}", "verify")
    return target


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            parts = Path(name).parts
            if not name or name.startswith("/") or ".." in parts:
                raise ArkRuntimeError(CODE_ARTIFACT, f"不安全 zip 成员：{info.filename}", "extract")
            target = destination / name
            try:
                target.resolve().relative_to(destination.resolve())
            except ValueError as exc:
                raise ArkRuntimeError(CODE_ARTIFACT, f"zip 路径越界：{info.filename}", "extract") from exc
        zf.extractall(destination)


def _safe_extract_tar(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(archive, "r:*") as tf:
        members = []
        symlinks = []
        for member in tf.getmembers():
            name = member.name.replace("\\", "/")
            parts = Path(name).parts
            if not name or name.startswith("/") or ".." in parts:
                raise ArkRuntimeError(CODE_ARTIFACT, f"不安全 tar 成员：{member.name}", "extract")
            if member.isdir() or member.isfile():
                target = (destination / name).resolve()
                try:
                    target.relative_to(root)
                except ValueError as exc:
                    raise ArkRuntimeError(CODE_ARTIFACT, f"tar 路径越界：{member.name}", "extract") from exc
                members.append(member)
                continue
            if member.issym():
                linkname = member.linkname or ""
                if not linkname or linkname.startswith("/"):
                    raise ArkRuntimeError(
                        CODE_ARTIFACT,
                        f"不安全 tar 软链接：{member.name} -> {member.linkname}",
                        "extract",
                    )
                resolved = ((destination / name).parent / linkname).resolve()
                try:
                    resolved.relative_to(root)
                except ValueError as exc:
                    raise ArkRuntimeError(
                        CODE_ARTIFACT,
                        f"tar 软链接越界：{member.name} -> {member.linkname}",
                        "extract",
                    ) from exc
                symlinks.append(member)
                continue
            if member.islnk():
                raise ArkRuntimeError(CODE_ARTIFACT, f"不支持 tar 硬链接：{member.name}", "extract")
            raise ArkRuntimeError(CODE_ARTIFACT, f"不支持 tar 成员类型：{member.name}", "extract")
        tf.extractall(destination, members=members)
        tf.extractall(destination, members=symlinks)

def _extract(archive: Path, destination: Path) -> None:
    if zipfile.is_zipfile(archive):
        _safe_extract_zip(archive, destination)
    else:
        _safe_extract_tar(archive, destination)


def _find_python(root: Path, entry: dict[str, Any]) -> Path:
    explicit = str(entry.get("python_rel") or "").strip()
    candidates = []
    if explicit:
        candidates.append(root / explicit)
    candidates.extend([root / "python.exe", root / "bin" / "python3", root / "bin" / "python", root / "python" / "python.exe", root / "python" / "bin" / "python3"])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    for candidate in root.rglob("python.exe" if util.is_windows() else "python3"):
        if candidate.is_file():
            return candidate.resolve()
    raise ArkRuntimeError(CODE_ARTIFACT, f"运行时包内找不到 Python：{root}", "extract")


def _prepare_embeddable(python: Path) -> None:
    """为 Windows embeddable 包补上 venv/ensurepip 所需的 site 路径。

    如果运行时包本身就是完整 Python，则此函数只会追加缺失的路径，不破坏
    已有配置。真正的 venv/ensurepip 文件必须在构建产物中提供。
    """
    if not util.is_windows():
        return
    pth = next(iter(sorted(python.parent.glob("python*._pth"))), None)
    if pth is None:
        return
    lines = pth.read_text(encoding="utf-8", errors="replace").splitlines()
    changed = False
    for required in ("Lib", "Lib\\site-packages", "import site"):
        if required not in lines:
            lines.append(required)
            changed = True
    if changed:
        pth.write_text("\\n".join(lines) + "\\n", encoding="utf-8")


def _restore_current(path: Path, raw: Optional[bytes]) -> None:
    """Put current.json back the way it was after a failed bootstrap."""
    try:
        if raw is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(raw)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except OSError:
        pass


def _retire_dir(path: Path) -> Optional[Path]:
    """Move a directory aside instead of deleting it in place.

    Windows refuses to unlink files that are mapped by a running process, and
    ``runtime bootstrap --force`` is often started *from* the very venv it is
    replacing.  Renaming the directory always succeeds; the stale copy is then
    pruned by the node retention policy.
    """
    if not path.exists():
        return None
    stale = path.with_name(f"{path.name}.stale-{util.now_stamp()}")
    try:
        path.rename(stale)
        return stale
    except OSError:
        pass
    try:
        shutil.rmtree(path)
        return None
    except OSError as exc:
        raise ArkRuntimeError(
            CODE_VERIFY,
            f"无法替换目录（被占用）：{path}: {exc}",
            "venv",
        ) from exc


def _create_venv(python: Path, venv: Path, force: bool = False) -> Path:
    if force and venv.exists():
        _retire_dir(venv)
    if not (venv / ("Scripts" if util.is_windows() else "bin") / ("python.exe" if util.is_windows() else "python")).exists():
        rc, out, err = _run_python(python, ["-m", "venv", str(venv)], timeout=180)
        if rc != 0:
            raise ArkRuntimeError(CODE_VERIFY, f"创建 venv 失败：{util.redact((out or err).strip())[:800]}", "venv")
    target = venv / ("Scripts/python.exe" if util.is_windows() else "bin/python")
    if not target.is_file():
        raise ArkRuntimeError(CODE_VERIFY, f"venv Python 不存在：{target}", "venv")
    return target


def _install_requirements(python: Path, requirements: Path, offline: bool = False,
                          timeout: float = 600.0, find_links: Optional[Path] = None) -> None:
    args = ["-m", "pip", "install", "--disable-pip-version-check", "-r", str(requirements)]
    has_wheelhouse = find_links is not None and find_links.is_dir()
    if has_wheelhouse:
        args.extend(["--find-links", str(find_links)])
    # A bundled wheelhouse is the zero-install contract; never fall through to PyPI.
    if offline or has_wheelhouse:
        args.extend(["--no-index"])
    rc, out, err = _run_python(python, args, timeout=timeout)
    if rc != 0:
        raise ArkRuntimeError(CODE_LOCK, f"安装运行时依赖失败：{util.redact((out or err).strip())[:1200]}", "dependencies")


def persist_manifest(run_root: Path, manifest: dict[str, Any], requirements_file: Optional[Path]) -> Path:
    """Persist manifest and requirements into the runtime root.

    A node bootstrapped from a remote lock URL must keep working for later
    ``runtime check`` / ``runtime verify`` calls, which resolve the manifest
    relative to the runtime root. Without this, a fresh node can bootstrap and
    then immediately fail every follow-up command with BLOCKED_RUNTIME_UNAVAILABLE.
    """
    run_root.mkdir(parents=True, exist_ok=True)
    local_lock = run_root / "runtime.lock.json"
    local_lock.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    raw = str((manifest.get("requirements") or {}).get("path") or "requirements/runtime.lock").strip()
    if requirements_file is not None and requirements_file.is_file() and raw and not Path(raw).is_absolute():
        dest = run_root / raw
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(requirements_file, dest)
    return local_lock


def bootstrap(source: Optional[str] = None, root: Optional[Path] = None, requirements: Optional[str] = None,
              offline: bool = False, force: bool = False, timeout: float = 120.0,
              skip_install: bool = False) -> dict[str, Any]:
    manifest, base, source_text, lock_sha = load_manifest(source, timeout=timeout)
    run_root = root or runtime_root()
    run_root.mkdir(parents=True, exist_ok=True)
    key, entry = select_platform(manifest)
    python_version = str(entry.get("python_version") or "3.10.11")
    artifact = entry.get("artifact") or {}
    if not isinstance(artifact, dict):
        raise ArkRuntimeError(CODE_UNAVAILABLE, f"平台 {key} 缺少 artifact", "manifest")
    artifact_uri = str(artifact.get("uri") or "").strip()
    artifact_sha = str(artifact.get("sha256") or "").strip().lower()
    if not artifact_uri or len(artifact_sha) != 64:
        raise ArkRuntimeError(CODE_UNAVAILABLE, f"平台 {key} artifact URI/SHA 不完整", "manifest")
    expected_bytes = artifact.get("bytes")
    expected_bytes = int(expected_bytes) if expected_bytes is not None else None
    req = _requirements_path(manifest, base, requirements, root)
    req_sha = _sha256_file(req) if req.is_file() else ""
    expected_req_sha = str((manifest.get("requirements") or {}).get("sha256") or "").strip().lower()
    persist_manifest(run_root, manifest, req)
    if not req.is_file():
        raise ArkRuntimeError(CODE_LOCK, f"依赖锁不存在：{req}", "manifest")
    if expected_req_sha and req_sha != expected_req_sha:
        raise ArkRuntimeError(CODE_LOCK, "requirements/runtime.lock SHA-256 与清单不一致", "manifest")
    run_version = str(manifest.get("runtime_version") or f"{python_version}-{artifact_sha[:12]}")
    python_series = ".".join(python_version.split(".")[:2]) or "3.10"
    python_root = run_root / "python" / python_series / run_version
    current = read_current(run_root)
    if current and not force:
        check = _check_runtime(run_root, manifest, base, requirements, skip_pip=False, tts_required=False)
        base_mismatch = any(
            str(item.get("code") or "") == "RUNTIME_BASE_MISMATCH"
            for item in (check.get("warnings") or [])
            if isinstance(item, dict)
        )
        if base_mismatch:
            # A venv can import every package and still be based on an older
            # portable Python.  Treat that as a rebuild condition so a task
            # never runs on an environment different from the lock declaration.
            force = True
        elif check.get("ok") and _layout_complete(python_root, artifact_sha, run_version):
            return {**check, "reused": True, "manifest": source_text, "requirements": str(req)}
    cache = run_root / "cache" / "runtime"
    cache.mkdir(parents=True, exist_ok=True)
    artifact_name = Path(artifact_uri.split("?", 1)[0]).name or f"runtime-{python_version}"
    artifact_path = Path(artifact_name)
    archive = cache / f"{artifact_path.stem}-{artifact_sha[:12]}{artifact_path.suffix}"
    if not archive.is_file() or _sha256_file(archive) != artifact_sha:
        if offline:
            raise ArkRuntimeError(CODE_UNAVAILABLE, f"离线模式缺少运行时缓存：{archive}", "download")
        _download(artifact_uri, archive, expected_bytes, artifact_sha, timeout=timeout)
    else:
        archive = archive
    stamp = f"{os.getpid()}-{util.now_stamp()}"
    temp_dir = run_root / "cache" / f".extract-{stamp}"
    try:
        needs_extract = force or not _layout_complete(python_root, artifact_sha, run_version)
        if needs_extract:
            if python_root.exists():
                _retire_dir(python_root)
            temp_dir.mkdir(parents=True, exist_ok=False)
            _extract(archive, temp_dir)
            archive_root = str(entry.get("archive_root") or "").strip()
            extracted = temp_dir / archive_root if archive_root else temp_dir
            if not extracted.is_dir():
                raise ArkRuntimeError(CODE_ARTIFACT, f"运行时包缺少 archive_root：{archive_root}", "extract")
            python_root.parent.mkdir(parents=True, exist_ok=True)
            if python_root.exists():
                _retire_dir(python_root)
            os.replace(extracted, python_root)
            _write_layout_marker(python_root, artifact_sha, run_version)
        python = _find_python(python_root, entry)
        _prepare_embeddable(python)
        venv = run_root / "venvs" / "noahsark"
        venv_python = _create_venv(python, venv, force=force)
        if not skip_install:
            _install_requirements(
                venv_python, req, offline=offline,
                find_links=python_root / "wheelhouse",
            )
        previous = []
        if current and current.get("runtime_version") != run_version:
            previous = list(current.get("history") or [])
            previous.append({key: current[key] for key in ("runtime_version", "venv", "venv_python", "python_exe", "platform", "arch", "requirements_sha256", "lock_sha256", "switched_at") if key in current})
        record = {
            "schema": SCHEMA_CURRENT,
            "runtime_version": run_version,
            "python_version": python_version,
            "platform": key,
            "arch": identity.detect_arch(),
            "python_exe": str(python),
            "venv": str(venv),
            "venv_python": str(venv_python),
            "source": "portable",
            "artifact_sha256": artifact_sha,
            "artifact_bytes": expected_bytes,
            "lock_sha256": lock_sha,
            "requirements_sha256": req_sha,
            "installed_at": util.now_display(),
            "switched_at": util.now_display(),
            "history": previous[-10:],
        }
        current_path = _current_path(run_root)
        previous_raw = current_path.read_bytes() if current_path.is_file() else None
        util.atomic_write_json(current_path, record, 0o600)
        try:
            check = _check_runtime(run_root, manifest, base, requirements, skip_pip=skip_install, tts_required=False)
        except Exception:
            _restore_current(current_path, previous_raw)
            raise
        if not check.get("ok"):
            _restore_current(current_path, previous_raw)
            detail = "; ".join(
                str(item.get("detail") or "") for item in (check.get("blockers") or [])
            )[:600]
            raise ArkRuntimeError(
                CODE_VERIFY,
                f"新运行时校验未通过，已恢复上一份 current.json：{detail}",
                "verify",
            )
        return {**check, "reused": False, "manifest": source_text, "requirements": str(req), "current": str(current_path)}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def rollback(root: Optional[Path] = None, manifest_source: Optional[str] = None,
             version: Optional[str] = None, requirements: Optional[str] = None) -> dict[str, Any]:
    run_root = root or runtime_root()
    current = read_current(run_root)
    if not current:
        raise ArkRuntimeError(CODE_UNAVAILABLE, "current.json 不存在，不能回滚", "rollback")
    history = list(current.get("history") or [])
    if not history:
        raise ArkRuntimeError(CODE_UNAVAILABLE, "没有可回滚的历史运行时", "rollback")
    if version:
        index = next((i for i, item in enumerate(history) if item.get("runtime_version") == version), None)
        if index is None:
            raise ArkRuntimeError(CODE_UNAVAILABLE, f"历史中没有运行时 {version}", "rollback")
    else:
        index = len(history) - 1
    target = dict(history.pop(index))
    target["schema"] = SCHEMA_CURRENT
    target["history"] = history
    target["switched_at"] = util.now_display()
    target["source"] = target.get("source") or "portable"
    util.atomic_write_json(_current_path(run_root), target, 0o600)
    result = {"schema": SCHEMA_CHECK, "ok": True, "code": "OK", "action": "rollback", "current": target}
    if manifest_source:
        manifest, base, _, _ = load_manifest(manifest_source)
    result.update(_check_runtime(run_root, manifest, base, requirements, tts_required=False))
    return result


def check(source: Optional[str] = None, root: Optional[Path] = None, requirements: Optional[str] = None,
          skip_pip: bool = False, index: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    manifest, base, _, _ = load_manifest(source)
    result = _check_runtime(root or runtime_root(), manifest, base, requirements, skip_pip=skip_pip)
    if index is not None:
        report = index_lock_report(index, read_current(root or runtime_root()))
        result["index_lock"] = report
        if not report.get("ok"):
            result["blockers"] = list(result.get("blockers") or []) + list(report.get("blockers") or [])
            result["ok"] = False
            result["code"] = str(report.get("code") or CODE_CLIENT_STALE)
    return result


def require(source: Optional[str] = None, root: Optional[Path] = None, requirements: Optional[str] = None,
            skip_pip: bool = False) -> dict[str, Any]:
    result = check(source=source, root=root, requirements=requirements, skip_pip=skip_pip)
    if not result.get("ok"):
        blocker = (result.get("blockers") or [{}])[0]
        raise ArkRuntimeError(str(blocker.get("code") or CODE_UNAVAILABLE), str(blocker.get("detail") or "运行时不可用"), "check")
    return result


def write_task_evidence(task_dir: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Merge runtime evidence into an existing task registration."""
    path = Path(task_dir).expanduser().resolve() / "task.json"
    if not path.is_file():
        raise ArkRuntimeError(CODE_ENV, f"任务目录缺少 task.json：{path}", "evidence")
    payload = util.read_json(path)
    if not isinstance(payload, dict):
        raise ArkRuntimeError(CODE_ENV, f"task.json 不是 JSON 对象：{path}", "evidence")
    context = str(payload.get("context") or "").strip()
    required = bool(payload.get("runtime_env_required")) or context == "platform_agent"
    payload["runtime_env"] = result
    payload["runtime_env_required"] = required
    payload["updated_at"] = util.now_display()
    util.atomic_write_json(path, payload, 0o600)
    return {**result, "task_dir": str(path.parent), "evidence_written": str(path), "required": required}


def run(args: argparse.Namespace) -> int:
    try:
        action = getattr(args, "runtime_command", None) or args.command
        if action == "evidence":
            result = evidence(
                None if getattr(args, "runtime_root", None) is None else Path(getattr(args, "runtime_root")).expanduser().resolve(),
                verify_imports=not bool(getattr(args, "no_imports", False)),
            )
            task_dir = getattr(args, "task_dir", None)
            if task_dir:
                result = write_task_evidence(Path(task_dir), result)
            util.emit(result)
            if bool(getattr(args, "require", False)) and not result.get("ok"):
                return util.EXIT_FAIL
            return util.EXIT_OK
        if action == "check":
            index_payload = None
            index_source = getattr(args, "index", None)
            if index_source:
                index_payload, _, _ = _read_json_source(index_source, timeout=30.0)
            result = check(
                getattr(args, "lock", None),
                None if getattr(args, "runtime_root", None) is None else runtime_root(getattr(args, "runtime_root", None)),
                getattr(args, "requirements", None),
                getattr(args, "skip_pip", False),
                index=index_payload,
            )
        elif action == "bootstrap":
            result = bootstrap(
                getattr(args, "lock", None),
                None if getattr(args, "runtime_root", None) is None else runtime_root(getattr(args, "runtime_root", None)),
                getattr(args, "requirements", None),
                bool(getattr(args, "offline", False)),
                bool(getattr(args, "force", False)),
                float(getattr(args, "timeout", 120.0)),
                bool(getattr(args, "skip_install", False)),
            )
        elif action == "rollback":
            result = rollback(
                None if getattr(args, "runtime_root", None) is None else runtime_root(getattr(args, "runtime_root", None)),
                getattr(args, "lock", None),
                getattr(args, "version", None),
                getattr(args, "requirements", None),
            )
        else:
            util.emit({"ok": False, "code": "RUNTIME_COMMAND_UNKNOWN", "command": action})
            return util.EXIT_USAGE
    except ArkRuntimeError as exc:
        util.emit(exc.as_dict())
        return util.EXIT_FAIL
    util.emit(result)
    return util.EXIT_OK if result.get("ok") else util.EXIT_FAIL
