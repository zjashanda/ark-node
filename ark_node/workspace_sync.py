"""OSS-first workspace repository sync.

The workspace repositories (``ark-node``, ``lstest``, ``burner``, ``usb-tree``) are treated
as a replaceable *base*.  A node downloads the exact package published on OSS,
verifies the tarball SHA-256 and (when published) every file's bytes/sha256,
stages it and atomically swaps it into ``<workspace>/repos/<name>``.  Task
scripts live under ``tasks/<task-id>/`` and are never overwritten by this
operation.

The previous package is kept under ``<repos>/.lkg/`` so a failed extraction
or verification cannot destroy the last known good base.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import util

DEFAULT_REPO_BASE = (
    "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/repos"
)
DEFAULT_REPOS = ("ark-node", "lstest", "burner", "usb-tree")
EXCLUDED_REPOS = ("ark-kb",)
SYNC_STATE_FILE = "last_sync.json"
LKG_KEEP = 1
CACHE_KEEP = 3
DEFAULT_TOOLS_SUFFIX = "/tools"
TOOLS_MANIFEST_NAME = "manifest.json"


class WorkspaceSyncError(RuntimeError):
    def __init__(self, code: str, detail: str, report: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.report = report or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "detail": self.detail, **self.report}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _http_json(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ark-node-workspace-sync"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise WorkspaceSyncError("BLOCKED_OSS_UNAVAILABLE", f"读取 {url} 失败：{exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceSyncError("BLOCKED_OSS_INVALID", f"{url} 不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise WorkspaceSyncError("BLOCKED_OSS_INVALID", f"{url} 顶层不是对象")
    return payload


def _download(url: str, target: Path, timeout: float) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "ark-node-workspace-sync"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, target.open("wb") as handle:
            shutil.copyfileobj(response, handle, length=1024 * 1024)
    except (urllib.error.URLError, OSError) as exc:
        try:
            target.unlink()
        except OSError:
            pass
        raise WorkspaceSyncError("BLOCKED_OSS_UNAVAILABLE", f"下载 {url} 失败：{exc}") from exc


def _safe_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members: list[tarfile.TarInfo] = []
    for member in archive.getmembers():
        name = member.name.replace("\\", "/")
        if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
            raise WorkspaceSyncError("BLOCKED_PACKAGE_UNSAFE", f"压缩包含绝对路径：{member.name}")
        parts = [part for part in name.split("/") if part]
        if any(part in ("..", ".") for part in parts):
            raise WorkspaceSyncError("BLOCKED_PACKAGE_UNSAFE", f"压缩包含上跳路径：{member.name}")
        if member.issym() or member.islnk():
            raise WorkspaceSyncError("BLOCKED_PACKAGE_UNSAFE", f"压缩包含链接：{member.name}")
        members.append(member)
    return members


def _verify_tree(root: Path, files: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    for item in files:
        rel = str(item.get("path") or "").replace("\\", "/")
        if not rel:
            problems.append("manifest 文件条目缺少 path")
            continue
        target = (root / rel).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            problems.append(f"manifest 路径越界：{rel}")
            continue
        if not target.is_file():
            problems.append(f"缺少文件：{rel}")
            continue
        expected_bytes = item.get("bytes")
        if expected_bytes is not None and target.stat().st_size != int(expected_bytes):
            problems.append(f"字节数不符：{rel}")
            continue
        expected_sha = str(item.get("sha256") or "").lower()
        if expected_sha and _sha256_file(target) != expected_sha:
            problems.append(f"sha256 不符：{rel}")
    return problems


def _sync_state_path(repos_root: Path) -> Path:
    return repos_root / SYNC_STATE_FILE


def _read_sync_state(repos_root: Path) -> dict[str, Any]:
    try:
        payload = json.loads(_sync_state_path(repos_root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_sync_state(repos_root: Path, name: str, detail: dict[str, Any]) -> None:
    state = _read_sync_state(repos_root)
    repos = state.get("repos")
    if not isinstance(repos, dict):
        repos = {}
    item = dict(detail)
    item["date"] = util.now_local().strftime("%Y-%m-%d")
    item["updated_at"] = util.now_display()
    repos[name] = item
    state.update({
        "schema": "ark.workspace-sync-state.v1",
        "updated_at": util.now_display(),
        "repos": repos,
    })
    path = _sync_state_path(repos_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _daily_hit(repos_root: Path, name: str) -> dict[str, Any] | None:
    item = (_read_sync_state(repos_root).get("repos") or {}).get(name)
    if not isinstance(item, dict):
        return None
    if item.get("date") != util.now_local().strftime("%Y-%m-%d"):
        return None
    target = repos_root / name
    if not target.is_dir() or _read_stamp(target) != str(item.get("commit") or ""):
        return None
    return item


def _prune_dir(path: Path, pattern: str, keep: int) -> None:
    if not path.is_dir():
        return
    items = sorted(
        (item for item in path.glob(pattern) if item.exists()),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for item in items[keep:]:
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            try:
                item.unlink()
            except OSError:
                pass


def _cleanup_install_artifacts(repos_root: Path, name: str) -> None:
    _prune_dir(repos_root / ".lkg", f"{name}-*", LKG_KEEP)
    _prune_dir(repos_root / ".cache", f"{name}-*.tar.gz", CACHE_KEEP)


def _read_stamp(target: Path) -> str:
    path = target / ".ark_version"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _local_dirty(target: Path) -> list[str]:
    """Return git status entries for a repo worktree; empty when clean or non-git."""
    if not (target / ".git").exists():
        return []
    try:
        result = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def _rename_with_retry(source: Path, target: Path, attempts: int = 6) -> None:
    last: OSError | None = None
    for index in range(attempts):
        try:
            source.rename(target)
            return
        except OSError as exc:
            last = exc
            if index + 1 < attempts:
                time.sleep(0.1 * (2 ** index))
    if last is not None:
        raise last


def _install_staged(staging: Path, target: Path, lkg: Path, pin: str) -> dict[str, Any]:
    stamp = (staging / ".ark_version")
    stamp.write_text(pin + "\n", encoding="utf-8", newline="\n")
    backup: Path | None = None
    lkg.mkdir(parents=True, exist_ok=True)
    if target.exists():
        backup = lkg / f"{target.name}-{util.now_stamp()}"
        if backup.exists():
            backup = lkg / f"{target.name}-{util.now_stamp()}-{os.getpid()}"
        _rename_with_retry(target, backup)
    try:
        _rename_with_retry(staging, target)
    except OSError as exc:
        if backup is not None and backup.exists() and not target.exists():
            _rename_with_retry(backup, target)
        raise WorkspaceSyncError("BLOCKED_PACKAGE_INSTALL", f"替换 {target} 失败：{exc}") from exc
    return {"backup": str(backup) if backup else "", "restored": False}


def sync_one(
    name: str,
    *,
    repos_root: Path,
    repo_base: str,
    timeout: float,
    apply: bool,
    force: bool,
) -> dict[str, Any]:
    base = repo_base.rstrip("/")
    meta_url = f"{base}/{name}/latest.json"
    target = repos_root / name
    report: dict[str, Any] = {
        "name": name,
        "target": str(target),
        "meta_url": meta_url,
        "action": "check",
        "ok": False,
        "problems": [],
    }
    try:
        meta = _http_json(meta_url, timeout)
    except WorkspaceSyncError as exc:
        report.update({"code": exc.code, "detail": exc.detail, "action": "blocked"})
        return report
    commit = str(meta.get("commit") or "").strip().lower()
    tarball = str(meta.get("tarball") or "").strip()
    expected_sha = str(meta.get("tarball_sha256") or "").strip().lower()
    tarball_url = str(meta.get("tarball_url") or f"{base}/{name}/{tarball}")
    files = meta.get("files") if isinstance(meta.get("files"), list) else []
    report.update({
        "commit": commit,
        "tarball": tarball,
        "tarball_sha256": expected_sha,
        "file_manifest": len(files),
    })
    if not commit or not tarball or not expected_sha:
        report.update({"code": "BLOCKED_OSS_METADATA_INCOMPLETE", "detail": "latest.json 缺少 commit/tarball/tarball_sha256", "action": "blocked"})
        return report
    if _read_stamp(target) == commit and not force:
        problems = _verify_tree(target, files) if files else []
        if not problems:
            if apply:
                _write_sync_state(repos_root, name, {
                    "commit": commit,
                    "tarball": tarball,
                    "tarball_sha256": expected_sha,
                    "action": "verified-up-to-date",
                })
                _cleanup_install_artifacts(repos_root, name)
            report.update({"ok": True, "action": "up-to-date", "code": "OK"})
            return report
        report["problems"] = problems
    if not apply:
        report.update({"ok": True, "action": "update-required", "code": "OK"})
        return report
    dirty = _local_dirty(target)
    if dirty:
        report.update({
            "code": "BLOCKED_LOCAL_DIRTY",
            "detail": "本地工作树有未提交改动，拒绝覆盖：" + "; ".join(dirty[:10]),
            "action": "blocked",
            "dirty": dirty[:50],
        })
        return report
    cache = repos_root / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"{name}-{commit[:12]}.tar.gz"
    if not archive.is_file() or _sha256_file(archive) != expected_sha:
        _download(tarball_url, archive, timeout)
    actual_sha = _sha256_file(archive)
    if actual_sha != expected_sha:
        report.update({"code": "BLOCKED_PACKAGE_SHA256", "detail": f"tarball sha256 不符：expected={expected_sha} actual={actual_sha}", "action": "blocked"})
        return report
    staging_root = repos_root / ".staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f"{name}-{commit[:12]}-", dir=str(staging_root)))
    try:
        try:
            with tarfile.open(archive, "r:gz") as tf:
                members = _safe_members(tf)
                tf.extractall(staging, members=members)
        except (tarfile.TarError, OSError) as exc:
            raise WorkspaceSyncError("BLOCKED_PACKAGE_EXTRACT", f"解压 {archive} 失败：{exc}") from exc
        problems = _verify_tree(staging, files) if files else []
        if problems:
            report.update({"code": "BLOCKED_PACKAGE_FILE_MISMATCH", "detail": "; ".join(problems[:20]), "action": "blocked", "problems": problems})
            return report
        installed = _install_staged(staging, target, repos_root / ".lkg", commit)
        _write_sync_state(repos_root, name, {
            "commit": commit,
            "tarball": tarball,
            "tarball_sha256": expected_sha,
            "action": "installed",
        })
        _cleanup_install_artifacts(repos_root, name)
        report.update({"ok": True, "action": "installed", "code": "OK", **installed})
    except WorkspaceSyncError as exc:
        report.update({"code": exc.code, "detail": exc.detail, "action": "blocked"})
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return report


def sync_many(
    names: list[str],
    *,
    repos_root: Path,
    repo_base: str = DEFAULT_REPO_BASE,
    timeout: float = 180.0,
    apply: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    repos_root = repos_root.expanduser().resolve()
    repo_base = str(repo_base or os.environ.get("ARK_REPO_BASE") or DEFAULT_REPO_BASE)
    names = [str(name).strip() for name in names if str(name).strip()]
    if not names:
        names = list(DEFAULT_REPOS)
    excluded = [name for name in names if name in EXCLUDED_REPOS]
    names = [name for name in names if name not in EXCLUDED_REPOS]
    report: dict[str, Any] = {
        "schema": "ark.workspace-sync.v1",
        "repos_root": str(repos_root),
        "workspace_root": str(util.workspace_root()),
        "workspace_root_source": util.workspace_root_source(),
        "repo_base": repo_base,
        "excluded": excluded,
        "apply": bool(apply),
        "repos": {},
    }
    if not names:
        report.update({"ok": False, "code": "BLOCKED_REPO_LIST_EMPTY", "detail": "no repositories to sync"})
        return report
    try:
        repos_root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        report.update({
            "ok": False,
            "code": "BLOCKED_WORKSPACE_UNWRITABLE",
            "detail": (
                f"repos root is not writable: {repos_root} "
                f"(source {util.workspace_root_source()}, error {error}); {util.path_advice()}"
            ),
        })
        return report
    ok = True
    for name in names:
        if apply and not force:
            daily = _daily_hit(repos_root, name)
            if daily is not None:
                report["repos"][name] = {
                    "name": name,
                    "ok": True,
                    "action": "daily-up-to-date",
                    "code": "OK",
                    "commit": daily.get("commit"),
                    "tarball": daily.get("tarball"),
                    "tarball_sha256": daily.get("tarball_sha256"),
                    "target": str(repos_root / name),
                }
                continue
        try:
            item = sync_one(
                name,
                repos_root=repos_root,
                repo_base=repo_base,
                timeout=timeout,
                apply=bool(apply),
                force=bool(force),
            )
        except OSError as error:
            item = {
                "name": name,
                "ok": False,
                "action": "blocked",
                "code": "BLOCKED_WORKSPACE_UNWRITABLE",
                "detail": (
                    f"repos root is not writable: {repos_root} "
                    f"(source {util.workspace_root_source()}, error {error}); {util.path_advice()}"
                ),
                "target": str(repos_root / name),
            }
        report["repos"][name] = item
        ok = ok and bool(item.get("ok"))
    managed = set(names) | set(EXCLUDED_REPOS) | {".cache", ".staging", ".lkg", ".tmp"}
    try:
        extra = sorted(
            item.name
            for item in repos_root.iterdir()
            if item.is_dir() and item.name not in managed and not item.name.startswith(".")
        )
    except OSError:
        extra = []
    report["extra"] = extra
    report["ok"] = ok
    report["code"] = "OK" if ok else "BLOCKED_WORKSPACE_SYNC"
    return report


def _tools_platform_key() -> str:
    if os.name == "nt":
        return "win-x64"
    return "linux-x64"


def tools_base_from(repo_base: str, override: str | None = None) -> str:
    """tools 基址：显式 override > 由 repos 基址推导（.../repos -> .../tools）。"""
    if override:
        return override.rstrip("/")
    base = str(repo_base or DEFAULT_REPO_BASE).rstrip("/")
    if base.endswith("/repos"):
        return base[: -len("/repos")] + DEFAULT_TOOLS_SUFFIX
    return base + DEFAULT_TOOLS_SUFFIX


def _platform_entries(tool_entry: dict[str, Any]) -> dict[str, Any] | None:
    for key in (_tools_platform_key(), "win-x64" if os.name == "nt" else "linux-x64"):
        entry = tool_entry.get(key)
        if isinstance(entry, dict):
            return entry
    return None


def _iter_tool_entries(manifest: dict[str, Any]) -> list[tuple[str, dict[str, Any], bool]]:
    """Return ``(name, entry, flat)`` for every installable tool.

    Two published shapes are supported:

    * ``ark.tools-manifest.v1``: ``tools`` is an object keyed by tool name and
      each value is a platform map (``win-x64`` / ``linux-x64``).
    * ``ark.tools.v1``: ``tools`` is a flat list with ``name``, ``url``,
      ``bytes`` and ``sha256``.  This is the shape emitted by the Cradle
      release framework and consumed by the zero-install node bootstrap.
    """
    raw = manifest.get("tools")
    entries: list[tuple[str, dict[str, Any], bool]] = []
    if isinstance(raw, dict):
        for name, tool_entry in raw.items():
            if not isinstance(tool_entry, dict):
                continue
            entry = _platform_entries(tool_entry)
            if entry is not None:
                entries.append((str(name), entry, False))
        return entries
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if name:
                entries.append((name, item, True))
    return entries


def sync_tools(
    *,
    workspace_root: Path,
    tools_base: str,
    timeout: float = 180.0,
    apply: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """按 OSS manifest 同步共享工具到 <workspace>/tools（sha256/bytes 校验）。"""
    workspace_root = workspace_root.expanduser().resolve()
    root = (workspace_root / "tools").resolve()
    manifest_url = f"{tools_base.rstrip('/')}/{TOOLS_MANIFEST_NAME}"
    report: dict[str, Any] = {
        "schema": "ark.tools-sync.v1",
        "tools_root": str(root),
        "manifest_url": manifest_url,
        "apply": bool(apply),
        "ok": False,
        "tools": {},
    }
    try:
        manifest = _http_json(manifest_url, timeout)
    except WorkspaceSyncError as exc:
        report.update({"code": exc.code, "detail": exc.detail})
        return report
    object_base = str(manifest.get("oss_object_base") or "").rstrip("/")
    entries = _iter_tool_entries(manifest)
    if not entries:
        report.update({"code": "BLOCKED_OSS_METADATA_INCOMPLETE", "detail": "tools manifest 没有 tools 条目"})
        return report

    ok = True
    for name, entry, flat in entries:
        item: dict[str, Any] = {"name": name, "ok": False, "action": "check"}
        report["tools"][str(name)] = item
        if str(entry.get("status") or "").upper() == "PENDING":
            item.update({"code": "SKIP_PENDING", "detail": "manifest 标记 PENDING"})
            continue
        if flat:
            # ``ark.tools.v1`` entries usually carry only ``name`` + ``url``.
            # Installing by name preserves the tools/<name> layout expected by
            # the sync engine and by the node bootstrap.
            rel = str(entry.get("local_path") or name).strip()
        else:
            rel = str(entry.get("local_path") or "").strip()
        oss_key = str(entry.get("oss_key") or "").strip()
        direct_url = str(entry.get("url") or entry.get("uri") or "").strip()
        expected_sha = str(entry.get("sha256") or "").strip().lower()
        expected_bytes = int(entry.get("bytes") or 0)
        item.update({
            "version": entry.get("version") or manifest.get("version"),
            "sha256": expected_sha,
            "bytes": expected_bytes,
        })
        if not rel or (not direct_url and not (object_base and oss_key)) or not expected_sha or expected_bytes <= 0:
            item.update({
                "code": "BLOCKED_OSS_METADATA_INCOMPLETE",
                "detail": "条目缺少 local_path/url(或 oss_key)/sha256/bytes",
            })
            ok = False
            continue
        target = (root / rel).expanduser()
        try:
            target.resolve().relative_to(root)
        except ValueError:
            item.update({"code": "BLOCKED_PATH_ESCAPE", "detail": f"local_path 越界：{rel}"})
            ok = False
            continue
        item["target"] = str(target)
        if target.is_file() and not force:
            actual = _sha256_file(target)
            if actual == expected_sha and target.stat().st_size == expected_bytes:
                item.update({"ok": True, "action": "up-to-date", "code": "OK"})
                continue
        if not apply:
            item.update({"ok": True, "action": "update-required", "code": "OK"})
            continue
        url = direct_url or f"{object_base}/{oss_key.lstrip('/')}"
        temp = target.with_name(target.name + ".new")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _download(url, temp, timeout)
            actual = _sha256_file(temp)
            size = temp.stat().st_size
            if actual != expected_sha or size != expected_bytes:
                temp.unlink(missing_ok=True)
                item.update({
                    "code": "BLOCKED_TOOL_SHA256",
                    "detail": f"sha/bytes 不符：expected={expected_sha}/{expected_bytes} actual={actual}/{size}",
                })
                ok = False
                continue
            if not os.name == "nt":
                os.chmod(temp, 0o755)
            os.replace(temp, target)
            item.update({"ok": True, "action": "installed", "code": "OK"})
        except (WorkspaceSyncError, OSError) as exc:
            if temp.exists():
                temp.unlink(missing_ok=True)
            detail = getattr(exc, "detail", str(exc))
            item.update({"code": getattr(exc, "code", "BLOCKED_TOOL_DOWNLOAD"), "detail": detail})
            ok = False
    report["ok"] = ok
    if ok:
        report["code"] = "OK"
    return report


def run(args: Any) -> int:
    raw_root = str(getattr(args, "repos_root", "") or "").strip()
    if raw_root:
        repos_root = Path(raw_root).expanduser().resolve()
    else:
        workspace = Path(getattr(args, "workspace_root", "") or util.workspace_root()).expanduser().resolve()
        repos_root = (workspace / "repos").resolve()
    raw_repos = str(getattr(args, "repos", "") or "").split(",")
    names = [item.strip() for item in raw_repos if item.strip()]
    repo_base = str(getattr(args, "repo_base", "") or os.environ.get("ARK_REPO_BASE") or DEFAULT_REPO_BASE)
    report = sync_many(
        names,
        repos_root=repos_root,
        repo_base=repo_base,
        timeout=float(getattr(args, "timeout", 180.0)),
        apply=bool(getattr(args, "apply", False)),
        force=bool(getattr(args, "force", False)),
    )
    if bool(getattr(args, "sync_tools", True)):
        workspace_path = Path(
            getattr(args, "workspace_root", "") or util.workspace_root()
        ).expanduser().resolve()
        tools_report = sync_tools(
            workspace_root=workspace_path,
            tools_base=tools_base_from(repo_base, getattr(args, "tools_base", None)),
            timeout=float(getattr(args, "timeout", 180.0)),
            apply=bool(getattr(args, "apply", False)),
            force=bool(getattr(args, "force", False)),
        )
        report["tools"] = tools_report
        if bool(getattr(args, "apply", False)) and not tools_report.get("ok"):
            report["ok"] = False
    if report.get("excluded"):
        util.info("workspace sync 不处理 ark-kb：知识查询只走 8091")
    util.emit(report)
    if report.get("code") == "BLOCKED_REPO_LIST_EMPTY":
        return util.EXIT_USAGE
    return util.EXIT_OK if report.get("ok") else util.EXIT_FAIL
