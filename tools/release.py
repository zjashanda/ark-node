"""NoahsArk 一键发布：仓库包 → OSS → catalog → index → 校验（可含节点同步与智能体刷新）。

用法：
    python tools/release.py --check                        # 只核对当前一致性
    python tools/release.py --version 2.8.4 --note "..."   # 完整发布
    python tools/release.py --version 2.8.4 --note "..." --sync-nodes --agents

顺序（任一步失败即中止）：
    1 校验仓库已推送、工作区无关键改动
    2 先写 catalog 并提交推送，形成唯一内容提交
    3 从该提交重建仓库包（bundle + tarball + 元数据）
    4 上传 OSS 并逐个 sha 校验
    5 发布 index.json 并公开读回验证
    6 可选：强制同步节点 / 刷新智能体

`ark-node` 自身条目使用 ``main@$SELF`` / ``$SELF`` 占位，由
`build-index.py` 在构建时解析为本次内容提交，避免“先打包后改 catalog”
造成的 bundle、index 与 pin 三提交漂移。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "reports" / "repo-bundles"
CATALOG = ROOT / "templates" / "noahsark-index" / "catalog.json"
OSS_TOOLS = Path(__file__).resolve().parent
BUCKET = "listenai-test-internal-2"
ENDPOINT = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com"
PUBLIC = f"{ENDPOINT}/noahsark"

REPOS = {
    "lstest": ("D:/workstation/quattro/noahsark/repos/lstest",
               "zjashanda/lstest", "HEAD", False),
    "ark-kb": ("D:/workstation/quattro/noahsark/repos/ark-kb",
               "zjashanda/ark-kb", "HEAD", False),
    "ark-node": (str(ROOT).replace("\\", "/"), "zjashanda/ark-node", "HEAD", False),
    "burner": ("D:/workstation/quattro/noahsark/repos/burner",
               "zjashanda/burner", "HEAD", False),
}

PIN_IDS = {"lstest": "git.lstest", "ark-kb": "git.ark-kb", "ark-node": "git.ark-node",
           "burner": "git.burner"}


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{out.stderr.strip()[:200]}")
    return out.stdout.strip()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tarball_files(path: Path) -> list[dict]:
    """Per-file bytes/sha256 manifest for OSS-first node repair."""
    items: list[dict] = []
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            data = handle.read()
            items.append({
                "path": member.name.replace("\\", "/"),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    items.sort(key=lambda item: item["path"])
    return items


def catalog_pin(name: str) -> str | None:
    target = PIN_IDS.get(name)
    if not target:
        return None
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    found: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            if value.get("id") == target and value.get("commit"):
                found.append(str(value["commit"]))
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(data)
    return found[0] if found else None


def http_get(url: str, timeout: int = 40) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def check_repos() -> list[str]:
    problems = []
    for name, spec in REPOS.items():
        if spec is None:
            continue
        path, _, ref, needs_fetch = spec
        repo = Path(path)
        if not (repo / ".git").is_dir():
            problems.append(f"{name}: 不是 git 仓库 {repo}")
            continue
        if needs_fetch:
            continue
        try:
            head = git(repo, "rev-parse", "--short", ref)
            branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            dirty = git(repo, "status", "--porcelain", "--untracked-files=no")
        except RuntimeError as exc:
            problems.append(f"{name}: {exc}")
            continue
        if dirty:
            problems.append(f"{name}: 有未提交改动（{len(dirty.splitlines())} 项）@ {branch} {head}")
        else:
            print(f"  {name:<10} {branch} {head} 干净")
    return problems


def build(repos: list[str]) -> dict[str, dict]:
    STAGING.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    metas: dict[str, dict] = {}
    for name in repos:
        spec = REPOS.get(name)
        if not spec:
            print(f"  跳过 {name}（未配置构建源，沿用现有包）")
            continue
        path, full, ref, needs_fetch = spec
        repo = Path(path)
        if needs_fetch:
            try:
                git(repo, "-c", "credential.helper=", "fetch", "--quiet",
                    "https://github.com/%s.git" % full,
                    "main:refs/remotes/origin/main")
            except RuntimeError as exc:
                pin = catalog_pin(name)
                if not pin:
                    raise
                try:
                    git(repo, "cat-file", "-t", pin)
                except RuntimeError:
                    raise exc
                git(repo, "update-ref", "refs/remotes/origin/main", pin)
                print(f"  WARN {name} fetch failed, using catalog pin {pin[:12]}")
        commit = git(repo, "rev-parse", ref)
        short = commit[:12]
        for pattern in (f"{name}-*.bundle", f"{name}-*.tar.gz"):
            for old in STAGING.glob(pattern):
                old.unlink()
        bundle = STAGING / f"{name}-{short}.bundle"
        tarball = STAGING / f"{name}-{short}.tar.gz"
        git(repo, "bundle", "create", str(bundle), ref)
        git(repo, "archive", "--format=tar.gz", "-o", str(tarball), commit)
        meta = {
            "schema": "ark.repo-bundle.v1",
            "repo": full,
            "name": name,
            "commit": commit,
            "bundle": bundle.name,
            "sha256": sha256(bundle),
            "bytes": bundle.stat().st_size,
            "tarball": tarball.name,
            "tarball_sha256": sha256(tarball),
            "tarball_bytes": tarball.stat().st_size,
            "files": tarball_files(tarball),
            "generated_at": stamp,
        }
        (STAGING / f"{name}.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        metas[name] = meta
        print(f"  {name:<10} {short} bundle={meta['bytes']}B")
    return metas


def upload(repos: list[str]) -> None:
    sys.path.insert(0, str(OSS_TOOLS))
    from oss_publish import anon_get, normalize_endpoint, object_url, oss_put

    ak = os.environ.get("ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("ACCESS_KEY_SECRET", "").strip()
    if not ak or not sk:
        raise RuntimeError("缺少 ACCESS_KEY_ID / ACCESS_KEY_SECRET")
    endpoint = normalize_endpoint("oss-cn-beijing.aliyuncs.com")
    for name in repos:
        meta_path = STAGING / f"{name}.json"
        if not meta_path.is_file():
            print(f"  跳过 {name}（无元数据）")
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        for key_name, content_type in ((meta["bundle"], "application/octet-stream"),
                                       (meta.get("tarball"), "application/gzip")):
            if not key_name:
                continue
            data = (STAGING / key_name).read_bytes()
            key = f"noahsark/repos/{name}/{key_name}"
            status, _ = oss_put(BUCKET, endpoint, key, data, ak, sk,
                                visibility="public-read", content_type=content_type)
            if status not in (200, 201, 204):
                raise RuntimeError(f"上传 {key} 失败 status={status}")
        latest = json.dumps(meta, ensure_ascii=False, indent=2).encode()
        key = f"noahsark/repos/{name}/latest.json"
        status, _ = oss_put(BUCKET, endpoint, key, latest, ak, sk,
                            visibility="public-read", content_type="application/json")
        if status not in (200, 201, 204):
            raise RuntimeError(f"上传 {key} 失败 status={status}")
        url = object_url(BUCKET, endpoint, key)
        read_status, body = anon_get(url, timeout=30)
        ok = read_status == 200 and json.loads(body.decode())["sha256"] == meta["sha256"]
        if not ok:
            raise RuntimeError(f"{name} latest.json 回读校验失败 status={read_status}")
        print(f"  {name:<10} 上传并校验通过 {meta['commit'][:12]}")

    bootstrap = ROOT / "bin" / "agent-sync-bootstrap.py"
    if bootstrap.is_file():
        data = bootstrap.read_bytes()
        key = "noahsark/agent-sync-bootstrap.py"
        status, _ = oss_put(
            BUCKET,
            endpoint,
            key,
            data,
            ak,
            sk,
            visibility="public-read",
            content_type="text/x-python; charset=utf-8",
        )
        if status not in (200, 201, 204):
            raise RuntimeError(f"上传 {key} 失败 status={status}")
        url = object_url(BUCKET, endpoint, key)
        read_status, body = anon_get(url, timeout=30)
        if read_status != 200 or hashlib.sha256(body).hexdigest() != hashlib.sha256(data).hexdigest():
            raise RuntimeError(f"{key} 回读校验失败 status={read_status}")
        print(f"  runner      上传并校验通过 sha256={hashlib.sha256(data).hexdigest()[:12]}")


def local_repo_commits() -> dict[str, str]:
    commits: dict[str, str] = {}
    for name, spec in REPOS.items():
        if not spec:
            continue
        repo = Path(spec[0])
        commits[name] = git(repo, "rev-parse", "HEAD")
    return commits


def prepare_catalog(version: str, commits: dict[str, str]) -> str:
    """Write all active repo pins before packaging.

    The ark-node entry is symbolic (``$SELF``) and is resolved by build-index.py
    to the commit that contains this catalog. That removes the previous ordering
    defect where the bundle was built before the catalog commit.
    """
    text = CATALOG.read_text(encoding="utf-8")
    data = json.loads(text)
    old_version = data.get("version")
    if f'"version": "{old_version}",' not in text:
        raise RuntimeError(f"catalog 版本行格式不符：{old_version}")
    text = text.replace(f'"version": "{old_version}",', f'"version": "{version}",', 1)

    # Replace every active reference that still points at the previous repo pin.
    # Ark-node references are symbolic so the commit can be known before the
    # commit exists. Other repos already have immutable commits at this point.
    for entry_id in PIN_IDS.values():
        match = re.search(
            r'("id"\s*:\s*"' + re.escape(entry_id) + r'"[\s\S]{0,500}?"version"\s*:\s*")([^"]+)("[\s\S]{0,500}?"commit"\s*:\s*")([^"]+)(")',
            text,
        )
        if not match:
            raise RuntimeError(f"catalog 缺少完整 pin 条目 {entry_id}")
        old_ver, old_commit = match.group(2), match.group(4)
        name = next(key for key, value in PIN_IDS.items() if value == entry_id)
        if name == "ark-node":
            new_ver, new_commit = "main@$SELF", "$SELF"
        else:
            commit = commits[name]
            new_ver, new_commit = f"main@{commit[:12]}", commit
        text = text.replace(old_ver, new_ver)
        text = text.replace(old_commit, new_commit)
        print(f"  {entry_id:<14} {old_ver} -> {new_ver}")

    json.loads(text)
    CATALOG.write_text(text, encoding="utf-8", newline="")
    print(f"  catalog 版本 {old_version} -> {version}")
    return text


def _github_request(method: str, path: str, body: dict | None = None) -> dict:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("缺少 GITHUB_TOKEN，无法使用 GitHub API 推送")
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "noahsark-release",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"GitHub API {method} {path} 失败 {exc.code}: {detail}") from exc


def github_api_push(repo: str, branch: str, commit: str) -> str:
    """Push a local commit over the GitHub Git Data API.

    The API creates an equivalent commit object without Git's trailing message
    newline, so the local branch is rewritten to the API commit after verifying
    that the tree is identical. This is the fallback for unreliable Git HTTPS
    transport and keeps every downstream pin on the actual remote commit.
    """
    remote = _github_request("GET", f"/repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
    if remote == commit:
        return commit
    parent = git(ROOT, "rev-parse", f"{commit}^")
    if remote != parent:
        raise RuntimeError(f"{repo} 远端 {branch}={remote} 不是本地提交父提交 {parent}")
    parent_tree = _github_request("GET", f"/repos/{repo}/git/commits/{parent}")["tree"]["sha"]
    entries = []
    diff = git(ROOT, "diff", "--name-status", "--no-renames", parent, commit)
    for line in diff.splitlines():
        status, path = line.split("\t", 1)
        if status == "D":
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            continue
        mode = git(ROOT, "ls-tree", commit, "--", path).split()[0]
        content = subprocess.check_output(["git", "-C", str(ROOT), "show", f"{commit}:{path}"])
        blob = _github_request(
            "POST",
            f"/repos/{repo}/git/blobs",
            {"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
        )
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
    tree = _github_request(
        "POST",
        f"/repos/{repo}/git/trees",
        {"base_tree": parent_tree, "tree": entries},
    )
    local_tree = git(ROOT, "rev-parse", f"{commit}^{{tree}}")
    if tree["sha"] != local_tree:
        raise RuntimeError(f"GitHub API tree {tree['sha']} != local tree {local_tree}")
    identity = {
        "name": git(ROOT, "show", "-s", "--format=%an", commit),
        "email": git(ROOT, "show", "-s", "--format=%ae", commit),
        "date": git(ROOT, "show", "-s", "--format=%aI", commit),
    }
    created = _github_request(
        "POST",
        f"/repos/{repo}/git/commits",
        {
            "message": git(ROOT, "show", "-s", "--format=%B", commit).rstrip("\n"),
            "tree": tree["sha"],
            "parents": [parent],
            "author": identity,
            "committer": identity,
        },
    )
    _github_request(
        "PATCH",
        f"/repos/{repo}/git/refs/heads/{branch}",
        {"sha": created["sha"], "force": False},
    )

    # Reproduce GitHub's commit object locally so HEAD and the remote ref agree.
    local_raw = subprocess.check_output(["git", "-C", str(ROOT), "cat-file", "commit", commit]).decode("utf-8")
    headers, _ = local_raw.split("\n\n", 1)
    rebuilt = headers + "\n\n" + created["message"].rstrip("\n")
    object_sha = subprocess.run(
        ["git", "-C", str(ROOT), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=rebuilt.encode("utf-8"),
        capture_output=True,
    )
    rebuilt_sha = object_sha.stdout.decode("ascii").strip()
    if rebuilt_sha != created["sha"]:
        raise RuntimeError(f"API 提交 {created['sha']} 无法在本地重建（得到 {rebuilt_sha}）")
    git(ROOT, "update-ref", f"refs/heads/{branch}", created["sha"], commit)
    return created["sha"]


def commit_push(note: str, version: str) -> str:
    git(ROOT, "add", "templates/noahsark-index/catalog.json")
    if git(ROOT, "status", "--porcelain", "--untracked-files=no", "--",
           "templates/noahsark-index/catalog.json"):
        git(ROOT, "-c", "user.name=bszheng", "-c", "user.email=bszheng@listenai.com",
            "commit", "-q", "-m", f"index: {version} {note}".strip())
    else:
        print("  catalog already contains this release; using current HEAD")
    commit = git(ROOT, "rev-parse", "HEAD")
    last_error = ""
    try:
        pushed = github_api_push("zjashanda/ark-node", "main", commit)
        print(f"  pushed {pushed[:12]} via GitHub API")
        return pushed
    except RuntimeError as exc:
        last_error = str(exc)[:300]
        print(f"  WARN GitHub API push failed: {last_error}")
    for alias in ("github-zjashanda", "github-zjashanda-443"):
        push_env = os.environ.copy()
        push_env["GIT_TERMINAL_PROMPT"] = "0"
        push_env["GCM_INTERACTIVE"] = "Never"
        res = subprocess.run(
            ["git", "-C", str(ROOT), "-c", "core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=20",
             "push", f"{alias}:zjashanda/ark-node.git", "main:main"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=push_env, timeout=90)
        if res.returncode == 0:
            print(f"  pushed {commit[:12]} via {alias}")
            return commit
        last_error = (res.stderr or res.stdout).strip()[:200]

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        pair = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        push_env = os.environ.copy()
        push_env["GIT_TERMINAL_PROMPT"] = "0"
        push_env["GCM_INTERACTIVE"] = "Never"
        res = subprocess.run(
            [
                "git", "-C", str(ROOT), "-c", "credential.helper=",
                "-c", f"http.extraHeader=Authorization: Basic {pair}",
                "push", "origin", "main:main",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=push_env, timeout=90,
        )
        if res.returncode == 0:
            print(f"  pushed {commit[:12]} via https")
            return commit
        last_error = (res.stderr or res.stdout).strip()[:200]
    if os.environ.get("ARK_ALLOW_PUSH_FAILURE") == "1":
        print(f"  WARN push pending: {last_error}")
        return commit
    raise RuntimeError(f"推送失败：{last_error}")


def publish_index(nodehub: str, metas: dict[str, dict], allow_republish: bool = False,
                  bundle_path: Path | None = None) -> None:
    import shlex

    nodehub_path = Path(nodehub)
    sftp = nodehub_path / "scripts" / "debug" / "sftp-put.py"
    runner = nodehub_path / "scripts" / "debug" / "ssh-run.py"
    if not sftp.is_file() or not runner.is_file():
        raise RuntimeError(f"找不到发布工具：{sftp} / {runner}")

    meta = metas.get("ark-node")
    if not meta:
        raise RuntimeError("缺少 ark-node 包元数据")
    bundle = bundle_path or STAGING / meta["bundle"]
    remote_bundle = f"/home/bszheng/{bundle.name}"

    res = subprocess.run([sys.executable, str(sftp), "bszt14", str(bundle), remote_bundle],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(f"上传 bundle 失败：{(res.stderr or res.stdout)[:200]}")

    ak = os.environ.get("ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("ACCESS_KEY_SECRET", "").strip()
    if not ak or not sk:
        raise RuntimeError("缺少 ACCESS_KEY_ID / ACCESS_KEY_SECRET")

    republish = " --allow-republish" if allow_republish else ""
    script = f"""set -u
cd /home/bszheng/ark-node-publish-2521 || exit 4
git remote set-url origin {shlex.quote(remote_bundle)}
GIT_TERMINAL_PROMPT=0 git fetch --quiet origin HEAD || exit 2
git reset --hard --quiet FETCH_HEAD
echo "HEAD=$(git rev-parse --short HEAD)"
env ACCESS_KEY_ID={shlex.quote(ak)} ACCESS_KEY_SECRET={shlex.quote(sk)} \\
  python3 templates/noahsark-index/publish-index.py --apply --yes --allow-dirty{republish}
echo "RC=$?"
"""
    local_script = STAGING / "_publish_index.sh"
    local_script.write_text(script, encoding="utf-8", newline="\n")
    remote_script = "/tmp/_release_publish.sh"
    up = subprocess.run([sys.executable, str(sftp), "bszt14", str(local_script), remote_script],
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if up.returncode != 0:
        raise RuntimeError(f"上传发布脚本失败：{(up.stderr or up.stdout)[:200]}")
    local_script.unlink(missing_ok=True)

    run = subprocess.run([sys.executable, str(runner), "bszt14", f"bash {remote_script}"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    out = (run.stdout or "") + (run.stderr or "")
    for line in out.splitlines():
        if line.startswith(("HEAD=", "RC=")) or "上传" in line or "版本" in line:
            print("  " + line.strip())
    if "RC=0" not in out:
        raise RuntimeError(f"publish-index 未成功：{out[-300:]}")


def publish_layers() -> None:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    uri = str((catalog.get("agent_instruction_sync") or {}).get("manifest_uri") or "")
    match = re.search(r"/agent-layers/generic/(v[0-9]+\.[0-9]+\.[0-9]+)/manifest\.json$", uri)
    if not match:
        print("  跳过 agent-layers：manifest_uri 未锁定不可变 generic 版本")
        return
    layer_version = match.group(1)
    package = ROOT / "build" / "noahsark-agent-layers" / layer_version
    source = ROOT / "templates" / "noahsark-index" / "agent-src" / layer_version
    build_script = ROOT / "templates" / "noahsark-index" / "build-agent-layers.py"
    if not package.is_dir():
        if not source.is_dir():
            raise RuntimeError(f"agent-layers 源目录不存在：{source}")
        build = subprocess.run(
            [sys.executable, str(build_script), "--source-dir", str(source),
             "--out-dir", str(package), "--layer-version", layer_version],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if build.returncode != 0:
            raise RuntimeError(f"agent-layers 构建失败：{(build.stdout or build.stderr)[-300:]}")
    script = ROOT / "templates" / "noahsark-index" / "publish-agent-layers.py"
    res = subprocess.run(
        [sys.executable, str(script), "--version", layer_version,
         "--package-dir", str(package), "--apply"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    out = (res.stdout or "") + (res.stderr or "")
    if res.returncode != 0:
        raise RuntimeError(f"agent-layers 发布失败：{out[-300:]}")
    print(f"  agent-layers {layer_version} 已发布并回读校验")


def verify_agent_layers(version: str) -> None:
    """Fail the release unless the online L2/L3 package and index pointer agree."""
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    sync = catalog.get("agent_instruction_sync") or {}
    manifest_uri = str(sync.get("manifest_uri") or "")
    match = re.search(r"/agent-layers/generic/(v[0-9]+\.[0-9]+\.[0-9]+)/manifest\.json$", manifest_uri)
    if not match:
        raise RuntimeError("catalog agent_instruction_sync.manifest_uri 不是 generic 版本包")
    layer_version = match.group(1)
    manifest = json.loads(http_get(manifest_uri).decode("utf-8"))
    if manifest.get("schema") != "ark.noahsark-agent-layers.v1":
        raise RuntimeError("agent-layers manifest schema 不符")
    if manifest.get("version") != layer_version:
        raise RuntimeError(f"agent-layers manifest version {manifest.get('version')} != {layer_version}")
    base = manifest_uri.rsplit("/", 1)[0]
    for name in ("l2", "l3"):
        spec = (manifest.get("layers") or {}).get(name) or {}
        data = http_get(f"{base}/{spec.get('uri')}")
        actual = hashlib.sha256(data).hexdigest()
        if len(data) != spec.get("bytes") or actual != spec.get("sha256"):
            raise RuntimeError(f"agent-layers {name} bytes/sha256 不符")
        print(f"  agent-layers {layer_version} {name} bytes={len(data)} sha256={actual[:12]} ok")
    index = json.loads(http_get(f"{PUBLIC}/index.json").decode("utf-8"))
    if index.get("version") != version:
        raise RuntimeError(f"OSS index version {index.get('version')} != {version}")
    if str((index.get("agent_instruction_sync") or {}).get("manifest_uri") or "") != manifest_uri:
        raise RuntimeError("index.json agent_instruction_sync.manifest_uri 与 catalog 不一致")
    try:
        legacy = json.loads(http_get(f"{PUBLIC}/agent-rules.json").decode("utf-8"))
    except Exception:  # noqa: BLE001 - legacy tombstone is checked separately
        print("  agent-rules.json 读取失败（不影响新链路）")
    else:
        if legacy.get("status") == "deprecated":
            print("  agent-rules.json 已标记 deprecated")
        else:
            print("  WARN agent-rules.json 仍非 deprecated，完成智能体迁移后应收口")


def refresh_agents(version: str, nodehub: str, previous: str) -> None:
    """Refresh managed agents through the unified agent-sync path.

    Version-string replacement is deliberately gone: it made stale instructions
    look updated without replacing L2/L3. The migration tool lists and updates
    only agents carrying ARK_RULES/TIER1, and verifies changed=false afterwards.
    """
    tool = Path(__file__).resolve().parent / "migrate_agents.py"
    if not tool.is_file():
        raise RuntimeError(f"找不到 {tool}")
    workspaces = [
        item.strip()
        for item in os.environ.get(
            "ARK_AGENT_WORKSPACES", "66f56c0f-69cd-43ef-b7c6-c582889dd600"
        ).split(",")
        if item.strip()
    ]
    command = [sys.executable, str(tool), "--apply", "--multica-bin",
               os.environ.get("MULTICA_BIN", "multica")]
    for workspace in workspaces:
        command += ["--workspace-id", workspace]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
    )
    out = (result.stdout or "") + (result.stderr or "")
    for line in out.splitlines():
        if line.strip():
            print("  " + line.strip())
    if result.returncode != 0:
        raise RuntimeError(f"智能体同步未全部通过：{out[-500:]}")


def verify(version: str, metas: dict[str, dict]) -> None:
    index = json.loads(http_get(f"{PUBLIC}/index.json").decode("utf-8"))
    if index.get("version") != version:
        raise RuntimeError(f"OSS index 版本 {index.get('version')} != {version}")
    print(f"  index.json version={index['version']}")
    index_commit = str((index.get("git") or {}).get("commit") or "")
    if index_commit != metas["ark-node"]["commit"]:
        raise RuntimeError(
            f"index content commit {index_commit[:12]} != ark-node bundle {metas['ark-node']['commit'][:12]}"
        )
    self_item = next(
        (item for item in index.get("items") or [] if item.get("id") == PIN_IDS["ark-node"]),
        None,
    )
    if not self_item or self_item.get("source_commit") != index_commit:
        raise RuntimeError("index git.ark-node source_commit != index content commit")
    print(f"  self pin={index_commit[:12]} == content commit")
    for name in metas:
        meta = json.loads(http_get(f"{PUBLIC}/repos/{name}/latest.json").decode("utf-8"))
        if meta["commit"] != metas[name]["commit"]:
            raise RuntimeError(f"{name} latest.json commit 不符")
        print(f"  {name:<10} latest.json commit={meta['commit'][:12]} ok")
    bootstrap = ROOT / "bin" / "agent-sync-bootstrap.py"
    if bootstrap.is_file():
        local = bootstrap.read_bytes()
        remote = http_get(f"{PUBLIC}/agent-sync-bootstrap.py")
        if hashlib.sha256(local).hexdigest() != hashlib.sha256(remote).hexdigest():
            raise RuntimeError("agent-sync-bootstrap.py 与本地源不一致")
        print(f"  runner      agent-sync-bootstrap.py sha256={hashlib.sha256(remote).hexdigest()[:12]} ok")


def main() -> int:
    parser = argparse.ArgumentParser(description="NoahsArk 一键发布")
    parser.add_argument("--version", default="")
    parser.add_argument("--note", default="")
    parser.add_argument("--check", action="store_true", help="只核对仓库干净度与 OSS 一致性")
    parser.add_argument("--repos", default="lstest,ark-kb,ark-node")
    parser.add_argument("--sync-nodes", action="store_true")
    parser.add_argument("--agents", action="store_true")
    parser.add_argument("--previous-version", default="", help="刷新智能体时要把旧版本号替换成 --version")
    parser.add_argument("--allow-republish", action="store_true", help="允许重发同版本索引（仅用于发布后立即修正）")
    parser.add_argument("--nodehub", default="D:/workstation/quattro/nodehub")
    args = parser.parse_args()

    repos = [item.strip() for item in args.repos.split(",") if item.strip()]

    if args.check:
        step("核对仓库状态")
        problems = check_repos()
        if problems:
            for item in problems:
                print(f"  ✗ {item}")
            return 1
        step("核对 OSS")
        catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
        index = json.loads(http_get(f"{PUBLIC}/index.json").decode("utf-8"))
        print(f"  catalog={catalog['version']}  oss_index={index.get('version')}")
        if catalog["version"] != index.get("version"):
            print("  ✗ catalog 与 OSS index 版本不一致")
            return 1
        for name, latest_name in (("lstest", "lstest"), ("ark-kb", "ark-kb"), ("ark-node", "ark-node")):
            meta = json.loads(http_get(f"{PUBLIC}/repos/{name}/latest.json").decode("utf-8"))
            print(f"  {name:<10} OSS commit={meta['commit'][:12]}")
        step("核对 agent-layers")
        verify_agent_layers(catalog["version"])
        print("\n结论：一致")
        return 0

    if not args.version:
        print("需要 --version 或 --check", file=sys.stderr)
        return 2

    step("1 校验仓库")
    problems = check_repos()
    if problems:
        for item in problems:
            print(f"  ✗ {item}")
        return 1

    step("2 更新 catalog 并提交")
    prepare_catalog(args.version, local_repo_commits())
    content_commit = commit_push(args.note or args.version, args.version)
    print(f"  content commit={content_commit}")

    step("3 重建仓库包")
    metas = build(repos)
    if metas.get("ark-node", {}).get("commit") != content_commit:
        raise RuntimeError("ark-node bundle commit != catalog content commit")

    step("4 上传 OSS")
    upload(list(metas.keys()))

    step("5 发布 agent-layers")
    publish_layers()

    step("6 发布并验证 index")
    publish_index(args.nodehub, metas, args.allow_republish)

    step("7 验证 agent-layers、index 与包元数据")
    verify_agent_layers(args.version)
    verify(args.version, metas)

    if args.sync_nodes:
        step("8 强制同步节点")
        nodehub = Path(args.nodehub)
        force = nodehub / "scripts" / "debug" / "force-sync.py"
        if force.is_file():
            windows = ["win000", "win002", "win003", "win004", "win005", "win006",
                       "win010", "bsp", "lsaswx", "bsz001", "pvm1005", "pvm1003"]
            subprocess.run([sys.executable, str(force), *windows])
        else:
            print("  未找到 force-sync.py，跳过")

    if args.agents:
        step("9 刷新智能体")
        refresh_agents(args.version, args.nodehub, args.previous_version)

    print("\n发布完成。节点将在 30 分钟内的自动同步中到位。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
