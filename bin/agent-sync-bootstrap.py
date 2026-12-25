#!/usr/bin/env python3
"""Zero-install bootstrap for ``ark-node agent-sync``.

Platform agents do not necessarily have the ``ark-node`` Python package on
``sys.path``. This script reads the pinned index, verifies the matching
ark-node tarball from the repository release metadata, caches it by commit and
SHA-256, then invokes the normal sync command with ``PYTHONPATH`` set.

It intentionally uses only the Python standard library. It never installs
packages, never writes credentials, and never edits agent instructions itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Optional

DEFAULT_INDEX = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json"
DEFAULT_META = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/repos/ark-node/latest.json"
SCHEMA = "ark.agent-sync-bootstrap.v1"


class BootstrapError(RuntimeError):
    def __init__(self, code: str, detail: str, stage: str = "preflight") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.stage = stage


def _open(uri: str, timeout: float):
    request = urllib.request.Request(uri, headers={"Cache-Control": "no-cache"})
    return urllib.request.urlopen(request, timeout=timeout)


def _read_json(uri: str, timeout: float) -> dict[str, Any]:
    try:
        with _open(uri, timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - converted to a stable error code
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", f"read {uri}: {exc}", "download") from exc
    if not isinstance(payload, dict):
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", f"{uri} is not a JSON object", "download")
    return payload


def _download(uri: str, target: Path, timeout: float, expected_bytes: Optional[int]) -> None:
    digest = hashlib.sha256()
    total = 0
    try:
        with _open(uri, timeout) as response, target.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                total += len(chunk)
    except Exception as exc:  # noqa: BLE001
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", f"download {uri}: {exc}", "download") from exc
    if expected_bytes is not None and total != expected_bytes:
        raise BootstrapError(
            "BLOCKED_ARK_NODE_UNAVAILABLE",
            f"tarball bytes {total} != expected {expected_bytes}",
            "verify",
        )
    actual = digest.hexdigest()
    try:
        expected = hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError as exc:
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", f"read tarball: {exc}", "verify") from exc
    if actual != expected:
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", "tarball digest changed while writing", "verify")
    target.with_suffix(target.suffix + ".sha256").write_text(actual + "\n", encoding="ascii")


def _safe_extract(tarball: Path, destination: Path) -> None:
    try:
        with tarfile.open(tarball, "r:gz") as archive:
            members = []
            for member in archive.getmembers():
                name = member.name.replace("\\", "/")
                parts = PurePosixPath(name).parts
                if not name or name.startswith("/") or ".." in parts:
                    raise BootstrapError(
                        "BLOCKED_ARK_NODE_UNAVAILABLE",
                        f"unsafe tar member: {member.name}",
                        "extract",
                    )
                if member.issym() or member.islnk() or member.isdev():
                    raise BootstrapError(
                        "BLOCKED_ARK_NODE_UNAVAILABLE",
                        f"unsupported tar member: {member.name}",
                        "extract",
                    )
                members.append(member)
            archive.extractall(destination, members=members)
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", f"extract tarball: {exc}", "extract") from exc


def _find_runner_root(destination: Path) -> Path:
    candidates = []
    for package in destination.rglob("ark_node"):
        if package.is_dir() and (package / "__init__.py").is_file():
            candidates.append(package.parent)
    if not candidates:
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", "tarball has no ark_node package", "extract")
    return sorted(candidates, key=lambda item: len(item.parts))[0]


def _cache_root(value: Optional[str]) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    if os.environ.get("ARK_RUNNER_CACHE"):
        return Path(os.environ["ARK_RUNNER_CACHE"]).expanduser().resolve()
    return (Path.home() / ".ark" / "runners").resolve()


def _valid_cached(root: Path, commit: str, sha256: str) -> bool:
    marker = root / ".runner.json"
    if not marker.is_file() or not (root / "ark_node" / "__init__.py").is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("commit") == commit and data.get("tarball_sha256") == sha256


def _write_current(cache: Path, target: Path, meta: dict[str, Any], index_uri: str) -> None:
    """Atomically record the runner that this node should use."""
    current = {
        "schema": "ark.runner.current.v1",
        "commit": meta.get("commit"),
        "tarball": meta.get("tarball"),
        "tarball_sha256": meta.get("tarball_sha256"),
        "path": str(target),
        "prepared_at": meta.get("prepared_at") or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "index_uri": index_uri,
    }
    path = cache / "current.json"
    temp = cache / f".current-{os.getpid()}-{int(time.time() * 1000)}.json"
    temp.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def prepare_runner(
    *,
    index_uri: str,
    meta_uri: str,
    cache_dir: Optional[str],
    timeout: float,
) -> tuple[Path, dict[str, Any]]:
    index = _read_json(index_uri, timeout)
    commit = str(((index.get("git") or {}).get("commit") if isinstance(index.get("git"), dict) else "") or "")
    if len(commit) < 12:
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", "index git.commit is missing", "preflight")
    meta = _read_json(meta_uri, timeout)
    if str(meta.get("commit") or "") != commit:
        raise BootstrapError(
            "BLOCKED_ARK_NODE_UNAVAILABLE",
            f"ark-node latest commit {meta.get('commit')} != index {commit}",
            "verify",
        )
    tarball_name = str(meta.get("tarball") or "").strip()
    sha256 = str(meta.get("tarball_sha256") or "").strip().lower()
    if not tarball_name or len(sha256) != 64:
        raise BootstrapError("BLOCKED_ARK_NODE_UNAVAILABLE", "tarball metadata is incomplete", "verify")
    expected_bytes = meta.get("tarball_bytes")
    if expected_bytes is not None:
        expected_bytes = int(expected_bytes)
    tarball_uri = urllib.parse.urljoin(meta_uri.rsplit("/", 1)[0] + "/", tarball_name)

    cache = _cache_root(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"ark-node-{commit[:12]}-{sha256[:12]}"
    if _valid_cached(target, commit, sha256):
        _write_current(cache, target, {"schema": SCHEMA, "commit": commit, "tarball": tarball_name, "tarball_sha256": sha256}, index_uri)
        return target, {"schema": SCHEMA, "commit": commit, "tarball_sha256": sha256, "cache": str(target), "reused": True}

    stamp = f"{os.getpid()}-{int(time.time() * 1000)}"
    temp_dir = cache / f".extract-{stamp}"
    temp_tar = cache / f".download-{stamp}.tar.gz"
    try:
        _download(tarball_uri, temp_tar, timeout, expected_bytes)
        actual = hashlib.sha256(temp_tar.read_bytes()).hexdigest()
        if actual != sha256:
            raise BootstrapError(
                "BLOCKED_ARK_NODE_UNAVAILABLE",
                f"tarball sha256 {actual} != expected {sha256}",
                "verify",
            )
        temp_dir.mkdir(parents=True, exist_ok=False)
        _safe_extract(temp_tar, temp_dir)
        runner_root = _find_runner_root(temp_dir)
        if runner_root != temp_dir:
            # Normalize the cache root to the directory that contains ark_node.
            normalized = cache / f".normalized-{stamp}"
            shutil.move(str(runner_root), str(normalized))
            shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir = normalized
        marker = {
            "schema": SCHEMA,
            "commit": commit,
            "tarball": tarball_name,
            "tarball_sha256": sha256,
            "tarball_bytes": expected_bytes,
            "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        (temp_dir / ".runner.json").write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        os.replace(temp_dir, target)
        _write_current(cache, target, marker, index_uri)
        return target, {"schema": SCHEMA, **marker, "cache": str(target), "reused": False}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        try:
            temp_tar.unlink()
        except OSError:
            pass
        for artifact in cache.glob(f".download-{stamp}.tar.gz.sha256"):
            try:
                artifact.unlink()
            except OSError:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="prepare ark-node and run agent-sync without pip install")
    parser.add_argument("--index-uri", default=os.environ.get("ARK_INDEX_URI", DEFAULT_INDEX))
    parser.add_argument("--runner-meta-uri", default=os.environ.get("ARK_RUNNER_META_URI", DEFAULT_META))
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--prepare-only", action="store_true", help="prepare/cache runner and print its path")
    args, forwarded = parser.parse_known_args(argv)
    try:
        runner, meta = prepare_runner(
            index_uri=args.index_uri,
            meta_uri=args.runner_meta_uri,
            cache_dir=args.cache_dir,
            timeout=args.timeout,
        )
        if args.prepare_only:
            print(json.dumps({"ok": True, **meta, "runner": str(runner)}, ensure_ascii=False))
            return 0
        env = os.environ.copy()
        env["PYTHONPATH"] = str(runner) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        command = [sys.executable, "-m", "ark_node", "agent-sync"]
        if "--index-uri" not in forwarded:
            command += ["--index-uri", args.index_uri]
        command += forwarded
        return subprocess.call(command, cwd=str(runner), env=env)
    except BootstrapError as exc:
        print(
            json.dumps(
                {"ok": False, "code": exc.code, "stage": exc.stage, "detail": exc.detail},
                ensure_ascii=False,
            )
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to platform chat
        print(
            json.dumps(
                {"ok": False, "code": "BLOCKED_ARK_NODE_UNAVAILABLE", "stage": "runner", "detail": str(exc)},
                ensure_ascii=False,
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
