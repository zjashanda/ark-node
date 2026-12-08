"""NoahsArk 发布归档工具。

子命令：
  snapshot  从发布构建目录生成 ark-releases 版本快照
  verify    校验快照完整性、版本一致性和标签
  restore   把快照还原到指定目录

默认 dry-run；只有显式 --apply 才写归档仓库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_BUILD = "ark.release-archive.build-info.v1"
SCHEMA_CHANNEL = "ark.release-channel.v1"
SCHEMA_BUNDLES = "ark.release-bundles.v1"

REQUIRED_FILES = (
    "index.json",
    "index.md",
    "manifest.json",
    "release-manifest.json",
    "build-info.json",
    "checksums.sha256",
)
GENERATED = {"checksums.sha256", "build-info.json", "bundles.json"}

ALLOWED_SUFFIXES = {".json", ".md", ".txt", ".yaml", ".yml"}
FORBIDDEN_SUFFIXES = {
    ".bundle",
    ".tar",
    ".gz",
    ".tgz",
    ".zip",
    ".7z",
    ".bin",
    ".fw",
    ".fwpkg",
    ".img",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".pem",
    ".key",
}
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024


class ArchiveError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"invalid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ArchiveError(f"JSON object required: {path}")
    return payload


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise ArchiveError(f"git {' '.join(args)} failed: {result.stderr.strip()[:300]}")
    return result


def git_info(repo: Path) -> dict[str, Any]:
    commit = run_git(repo, "rev-parse", "HEAD", check=False)
    if commit.returncode != 0:
        return {"repo": str(repo), "commit": None, "branch": None, "dirty": None}
    branch = run_git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    dirty = run_git(repo, "status", "--porcelain", "--untracked-files=no", check=False)
    return {
        "repo": str(repo),
        "commit": commit.stdout.strip() or None,
        "branch": branch.stdout.strip() or None,
        "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None,
    }


def validate_version(version: str) -> None:
    import re

    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-.][A-Za-z0-9.]+)?", version):
        raise ArchiveError(f"invalid version: {version}")


def collect_payload(release_dir: Path) -> tuple[list[Path], list[Path], int]:
    files: list[Path] = []
    skipped: list[Path] = []
    total = 0
    for path in sorted(release_dir.rglob("*")):
        if path.is_symlink():
            raise ArchiveError(f"symlink not allowed: {path}")
        if not path.is_file():
            continue
        rel = path.relative_to(release_dir)
        if any(part in (".git", "__pycache__") for part in rel.parts):
            continue
        name = path.name
        if name in GENERATED:
            continue
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            skipped.append(rel)
            continue
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            raise ArchiveError(f"file type not allowed in archive: {rel}")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ArchiveError(f"file too large for git archive: {rel} ({size} bytes)")
        total += size
        files.append(rel)
    if total > MAX_TOTAL_BYTES:
        raise ArchiveError(f"payload too large for git archive: {total} bytes")
    return files, skipped, total


def build_bundles(release_manifest: dict[str, Any], version: str) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    repos = release_manifest.get("repos") or {}
    if isinstance(repos, dict):
        for name, value in repos.items():
            item: dict[str, Any] = {"name": name}
            if isinstance(value, dict):
                for key in ("commit", "bundle", "tarball", "oss_key", "uri", "sha256", "bytes"):
                    if key in value:
                        item[key] = value[key]
            else:
                item["commit"] = value
            entries.append(item)
    top = release_manifest.get("bundles")
    if isinstance(top, list):
        for value in top:
            if isinstance(value, dict) and value not in entries:
                entries.append(value)
    return {"schema": SCHEMA_BUNDLES, "version": version, "bundles": entries}


def check_version_consistency(release_dir: Path, version: str) -> None:
    index = read_json(release_dir / "index.json")
    if str(index.get("version")) != version:
        raise ArchiveError(
            f"index.json version {index.get('version')} != {version}"
        )
    for name in ("manifest.json", "release-manifest.json"):
        path = release_dir / name
        if not path.exists():
            continue
        payload = read_json(path)
        if payload.get("version") and str(payload["version"]) != version:
            raise ArchiveError(f"{name} version {payload['version']} != {version}")


def write_checksums(root: Path) -> None:
    lines: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == "checksums.sha256":
            continue
        lines.append(f"{sha256_file(path)}  {rel}")
    (root / "checksums.sha256").write_text(
        "\n".join(lines) + "\n", encoding="utf-8", newline="\n"
    )


def snapshot(args: argparse.Namespace) -> int:
    release_dir = Path(args.release_dir).expanduser().resolve()
    archive_repo = Path(args.archive_repo).expanduser().resolve()
    version = str(args.version)
    validate_version(version)

    if not release_dir.is_dir():
        raise ArchiveError(f"release dir not found: {release_dir}")
    if not archive_repo.is_dir():
        raise ArchiveError(f"archive repo not found: {archive_repo}")

    for name in ("index.json", "index.md", "manifest.json", "release-manifest.json"):
        if not (release_dir / name).is_file():
            raise ArchiveError(f"missing required file: {name}")

    check_version_consistency(release_dir, version)
    files, skipped, total_bytes = collect_payload(release_dir)

    release_manifest = read_json(release_dir / "release-manifest.json")
    bundles = build_bundles(release_manifest, version)
    notes = ""
    if args.notes_file:
        notes = Path(args.notes_file).read_text(encoding="utf-8")
    elif args.notes:
        notes = str(args.notes)
    elif (release_dir / "NOTES.md").is_file():
        notes = (release_dir / "NOTES.md").read_text(encoding="utf-8")

    source = git_info(Path(args.source_repo).expanduser().resolve()) if args.source_repo else {}
    build_info = {
        "schema": SCHEMA_BUILD,
        "version": version,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "tool": {"name": "ark-node", "component": "archive_release"},
        "archive": {"file_count": len(files) + (1 if notes else 0), "total_bytes": total_bytes},
        "bundles": {
            "count": len(bundles["bundles"]),
            "storage": "oss",
        },
    }

    target = archive_repo / "releases" / version
    if target.exists() and not args.allow_replace:
        raise ArchiveError(f"release already archived: {target} (immutable)")

    summary = {
        "version": version,
        "release_dir": str(release_dir),
        "target": str(target),
        "file_count": len(files),
        "total_bytes": total_bytes,
        "skipped": [p.as_posix() for p in skipped],
        "bundles": len(bundles["bundles"]),
        "channel": args.channel,
        "apply": bool(args.apply),
    }
    if not args.apply:
        print(json.dumps({"ok": True, "dry_run": True, **summary}, ensure_ascii=False, indent=2))
        return 0

    tmp = archive_repo / "releases" / f".tmp-{version}-{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        for rel in files:
            dest = tmp / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(release_dir / rel, dest)
        write_json(tmp / "bundles.json", bundles)
        if notes:
            (tmp / "NOTES.md").write_text(notes.rstrip() + "\n", encoding="utf-8", newline="\n")
        write_json(tmp / "build-info.json", build_info)
        write_checksums(tmp)
        if target.exists():
            shutil.rmtree(target)
        tmp.replace(target)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    if args.channel:
        channel = {
            "schema": SCHEMA_CHANNEL,
            "channel": args.channel,
            "version": version,
            "tag": f"ark-v{version}",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        write_json(archive_repo / "channels" / f"{args.channel}.json", channel)

    if args.commit or args.tag or args.push:
        commit_release(archive_repo, version, args)
    print(json.dumps({"ok": True, "dry_run": False, **summary}, ensure_ascii=False, indent=2))
    return 0


def commit_release(archive_repo: Path, version: str, args: argparse.Namespace) -> None:
    tag = f"ark-v{version}"
    existing = run_git(archive_repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False)
    if existing.returncode == 0:
        raise ArchiveError(f"tag already exists: {tag} (tags are immutable)")

    user = []
    if args.git_user_name:
        user += ["-c", f"user.name={args.git_user_name}"]
    if args.git_user_email:
        user += ["-c", f"user.email={args.git_user_email}"]

    run_git(archive_repo, *user, "add", f"releases/{version}")
    if args.channel:
        run_git(archive_repo, *user, "add", f"channels/{args.channel}.json")
    run_git(archive_repo, *user, "commit", "-m", f"release: archive {version}")
    run_git(archive_repo, *user, "tag", "-a", tag, "-m", f"NoahsArk release {version}")

    if args.push:
        run_git(archive_repo, "push", "origin", "HEAD")
        run_git(archive_repo, "push", "origin", tag)


def parse_checksums(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if "  " not in line:
            raise ArchiveError(f"invalid checksum line: {line}")
        digest, rel = line.split("  ", 1)
        if len(digest) != 64:
            raise ArchiveError(f"invalid sha256: {rel}")
        entries[rel.strip()] = digest.strip().lower()
    return entries


def verify_version(archive_repo: Path, version: str, require_tag: bool = False) -> list[str]:
    errors: list[str] = []
    root = archive_repo / "releases" / version
    if not root.is_dir():
        return [f"release not found: {root}"]

    for name in REQUIRED_FILES:
        if not (root / name).is_file():
            errors.append(f"missing {name}")

    checksums_path = root / "checksums.sha256"
    if checksums_path.is_file():
        try:
            checksums = parse_checksums(checksums_path)
        except ArchiveError as exc:
            errors.append(str(exc))
            checksums = {}
        for rel, digest in checksums.items():
            path = root / rel
            if not path.is_file():
                errors.append(f"checksum target missing: {rel}")
                continue
            if sha256_file(path) != digest:
                errors.append(f"checksum mismatch: {rel}")
        for path in root.rglob("*"):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                if rel != "checksums.sha256" and rel not in checksums:
                    errors.append(f"file not in checksums: {rel}")

    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in FORBIDDEN_SUFFIXES:
            errors.append(f"forbidden binary in git archive: {path.relative_to(root).as_posix()}")

    if (root / "index.json").is_file():
        try:
            index = read_json(root / "index.json")
            if str(index.get("version")) != version:
                errors.append(f"index version {index.get('version')} != {version}")
        except ArchiveError as exc:
            errors.append(str(exc))

    if require_tag:
        tag = f"ark-v{version}"
        found = run_git(archive_repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False)
        if found.returncode != 0:
            errors.append(f"tag missing: {tag}")
        else:
            has_file = run_git(
                archive_repo,
                "cat-file",
                "-e",
                f"{tag}:releases/{version}/index.json",
                check=False,
            )
            if has_file.returncode != 0:
                errors.append(f"tag {tag} does not contain releases/{version}")

    channel_path = archive_repo / "channels" / "stable.json"
    if channel_path.is_file():
        try:
            channel = read_json(channel_path)
            target = str(channel.get("version") or "")
            if target and not (archive_repo / "releases" / target).is_dir():
                errors.append(f"channel stable points to missing release: {target}")
        except ArchiveError as exc:
            errors.append(str(exc))
    return errors


def verify(args: argparse.Namespace) -> int:
    archive_repo = Path(args.archive_repo).expanduser().resolve()
    errors = verify_version(archive_repo, str(args.version), args.require_tag)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"ok": True, "version": str(args.version)}, ensure_ascii=False, indent=2))
    return 0


def restore(args: argparse.Namespace) -> int:
    archive_repo = Path(args.archive_repo).expanduser().resolve()
    version = str(args.version)
    errors = verify_version(archive_repo, version, False)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2))
        return 2
    source = archive_repo / "releases" / version
    out = Path(args.out).expanduser().resolve()
    if out.exists() and any(out.iterdir()) and not args.force:
        raise ArchiveError(f"output dir not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        dest = out / item.name
        if item.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)
    print(json.dumps({"ok": True, "version": version, "out": str(out)}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="archive_release.py")
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="生成版本快照")
    snap.add_argument("--release-dir", required=True)
    snap.add_argument("--archive-repo", required=True)
    snap.add_argument("--version", required=True)
    snap.add_argument("--channel", default=None)
    snap.add_argument("--notes", default=None)
    snap.add_argument("--notes-file", default=None)
    snap.add_argument("--source-repo", default=".")
    snap.add_argument("--apply", action="store_true")
    snap.add_argument("--commit", action="store_true")
    snap.add_argument("--tag", action="store_true")
    snap.add_argument("--push", action="store_true")
    snap.add_argument("--allow-replace", action="store_true")
    snap.add_argument("--git-user-name", default=None)
    snap.add_argument("--git-user-email", default=None)
    snap.set_defaults(func=snapshot)

    ver = sub.add_parser("verify", help="校验版本快照")
    ver.add_argument("--archive-repo", required=True)
    ver.add_argument("--version", required=True)
    ver.add_argument("--require-tag", action="store_true")
    ver.set_defaults(func=verify)

    res = sub.add_parser("restore", help="还原快照到目录")
    res.add_argument("--archive-repo", required=True)
    res.add_argument("--version", required=True)
    res.add_argument("--out", required=True)
    res.add_argument("--force", action="store_true")
    res.set_defaults(func=restore)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except ArchiveError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    sys.exit(main())