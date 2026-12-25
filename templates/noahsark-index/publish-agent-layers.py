#!/usr/bin/env python3
"""NoahsArk 通用 L2/L3 智能体层包发布器：把已构建的 v1.0.0 包推到 OSS 不可变版本目录。

发布目标被严格钉死为::

    noahsark/agent-layers/generic/v1.0.0/{l2.md,l3.md,manifest.json}

设计约束
--------
* 默认 ``--dry-run``：只做本地校验并打印上传计划，**不发起任何 OSS 调用**（不写、不读）。
  只有显式 ``--apply`` 才会上传。
* 上传顺序固定为 ``l2.md -> l3.md -> manifest.json``；manifest 最后写，
  保证读者看到 manifest 时它描述的两层正文已经就位。
* 目标目录不可变：上传前先匿名探测三个远端对象。
  - 全部存在且逐字节一致：幂等跳过，不发任何 PUT；
  - 任一存在但内容不同：视为不可变冲突，在**任何 PUT 之前**失败；
  - 不存在：先确认匿名读通道可用（sentinel），再判定为「尚未发布」并上传。
* 阿里云 OSS 对无权列举的桶在对象不存在时返回 403 而非 404，因此 403/404
  不能直接当成读取失败；先探测一个已知存在的公开对象（sentinel），
  通道可用才把 403/404 当作缺失（口径与 publish-index.py 的 probe_sentinel 一致）。
* 上传后逐对象匿名回读，校验字节与 sha256 完全一致，否则视为失败。
* 只发布 agent-layers 版本目录，**永不触碰** ``noahsark/index.*`` 等固定指针。
* 凭据只从进程环境变量（ACCESS_KEY_ID / ACCESS_KEY_SECRET）读取，
  缺失即退出码 4；任何凭据值不落盘、不打印、不写进报告。

用法::

    # 只出计划（默认，不联网写入）
    python3 templates/noahsark-index/publish-agent-layers.py

    # 真正上传
    ACCESS_KEY_ID=... ACCESS_KEY_SECRET=... \\
        python3 templates/noahsark-index/publish-agent-layers.py --apply

退出码
------
0 成功（含 dry-run / 幂等跳过）
1 校验或上传失败
2 用法错误
3 NO_SOURCE：包目录或包文件缺失
4 FORBIDDEN：凭据缺失，或匿名读通道不可用无法判定存在性
5 NETWORK：准备/上传阶段的网络失败
6 CONFLICT：远端已有同名版本但内容不同（不可变版本禁止覆盖）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
TOOLS = REPO_ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import oss_publish  # noqa: E402  （先把 tools 注入 sys.path 再导入）

CHECK_SCRIPT = HERE / "build-agent-layers.py"
DEFAULT_PACKAGE = REPO_ROOT / "build" / "noahsark-agent-layers" / "v1.0.0"

DEFAULT_BUCKET = "listenai-test-internal-2"
DEFAULT_ENDPOINT = "https://oss-cn-beijing.aliyuncs.com"
# 已知存在的公开对象：仅用于确认匿名读通道可用（缺失=403 的桶无法区分缺失与被拒）。
SENTINEL_KEY = "noahsark/agent-template/latest/manifest.json"

EXPECTED_NODE = "generic"
EXPECTED_VERSION = "v1.0.0"
DESTINATION_PREFIX = "noahsark/agent-layers/%s/%s" % (EXPECTED_NODE, EXPECTED_VERSION)
VISIBILITY = "public-read"

MANIFEST_SCHEMA = "ark.noahsark-agent-layers.v1"
LAYER_ORDER = ("l2", "l3")
LAYER_FILES = {"l2": "l2.md", "l3": "l3.md"}
CONTENT_TYPES = {
    "l2.md": "text/markdown; charset=utf-8",
    "l3.md": "text/markdown; charset=utf-8",
    "manifest.json": "application/json; charset=utf-8",
}

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_NO_SOURCE = 3
EXIT_FORBIDDEN = 4
EXIT_NETWORK = 5
EXIT_CONFLICT = 6


class PublishError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class _OssSeam(object):
    """窄接口：发布器只通过这些动作访问 OSS，测试可整体替换成假实现。"""

    def __init__(self, module):
        self.normalize_endpoint = module.normalize_endpoint
        self.object_url = module.object_url
        self.sha256_bytes = module.sha256_bytes
        self.oss_put = module.oss_put
        self.anon_get = module.anon_get
        self.anon_status = module.anon_status


OSS = _OssSeam(oss_publish)


def _endpoint(ctx):
    return OSS.normalize_endpoint(ctx["endpoint"])


def _url(ctx, key):
    return OSS.object_url(ctx["bucket"], _endpoint(ctx), key)


def run_check(package_dir):
    """调用 build-agent-layers.py --check 校验本地包，离线且无副作用。"""
    if not package_dir.is_dir():
        raise PublishError("包目录不存在：%s" % package_dir, EXIT_NO_SOURCE)
    proc = subprocess.run(
        [sys.executable, str(CHECK_SCRIPT), "--check", "--out-dir", str(package_dir),
         "--layer-version", EXPECTED_VERSION],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
        raise PublishError(
            "包校验未通过（退出码 %d）\n%s" % (proc.returncode, detail)
        )


def load_manifest(package_dir):
    """读取并做边界校验：schema、作用域、版本、仅 l2/l3 两层。"""
    path = package_dir / "manifest.json"
    if not path.is_file():
        raise PublishError("缺少 manifest.json：%s" % path, EXIT_NO_SOURCE)
    try:
        manifest = json.loads(path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishError("manifest 无法解析：%s" % exc)
    if not isinstance(manifest, dict):
        raise PublishError("manifest 顶层必须是对象")
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise PublishError("manifest.schema 必须是 %s" % MANIFEST_SCHEMA)
    if manifest.get("node") != EXPECTED_NODE or manifest.get("role") != EXPECTED_NODE:
        raise PublishError("manifest 作用域必须是 %s" % EXPECTED_NODE)
    if manifest.get("version") != EXPECTED_VERSION:
        raise PublishError(
            "manifest.version 必须是 %s（实际 %r）"
            % (EXPECTED_VERSION, manifest.get("version"))
        )
    layers = manifest.get("layers")
    if not isinstance(layers, dict) or set(layers) != set(LAYER_ORDER):
        raise PublishError("manifest.layers 必须且只能包含 %s" % "/".join(LAYER_ORDER))
    return manifest


def _step(key, local, content_type):
    """构造一个上传步骤；读取本地字节并重算 sha256/字节数。"""
    data = local.read_bytes()
    return {
        "key": key,
        "local": local,
        "data": data,
        "digest": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "content_type": content_type,
    }


def assert_destination(key):
    """目标必须是固定不可变目录下的白名单对象；拒绝固定指针与任意路径。"""
    prefix = DESTINATION_PREFIX + "/"
    if not key.startswith(prefix):
        raise PublishError("拒绝写入非目标目录：%s" % key, EXIT_USAGE)
    if key[len(prefix):] not in ("l2.md", "l3.md", "manifest.json"):
        raise PublishError("拒绝写入非白名单对象：%s" % key, EXIT_USAGE)
    if key.startswith("noahsark/index"):
        raise PublishError("拒绝触碰固定指针：%s" % key, EXIT_USAGE)


def build_plan(manifest, package_dir):
    """返回 l2 -> l3 -> manifest 的上传计划，并复核每层 bytes/sha256。"""
    steps = []
    for layer in LAYER_ORDER:
        spec = manifest["layers"][layer]
        name = LAYER_FILES[layer]
        if spec.get("uri") != name:
            raise PublishError("manifest.layers.%s.uri 必须是 %s" % (layer, name))
        step = _step(DESTINATION_PREFIX + "/" + name, package_dir / name, CONTENT_TYPES[name])
        if spec.get("bytes") != step["bytes"] or spec.get("sha256") != step["digest"]:
            raise PublishError("%s 层的字节/sha 与 manifest 不符" % layer)
        steps.append(step)
    steps.append(
        _step(
            DESTINATION_PREFIX + "/manifest.json",
            package_dir / "manifest.json",
            CONTENT_TYPES["manifest.json"],
        )
    )
    for step in steps:
        assert_destination(step["key"])
    return steps


def probe_sentinel(ctx):
    """用一个已知存在的公开对象确认匿名读通道可用（缺失=403 的桶必须这样做）。"""
    return OSS.anon_status(_url(ctx, SENTINEL_KEY), timeout=30) == 200


def classify_remote(step, ctx):
    """判定单个远端对象状态：identical / absent / conflict，其余一律报错。"""
    url = _url(ctx, step["key"])
    status, body = OSS.anon_get(url, timeout=60)
    if status == 200:
        same = body == step["data"] and OSS.sha256_bytes(body) == step["digest"]
        return {
            "key": step["key"],
            "url": url,
            "status": status,
            "state": "identical" if same else "conflict",
        }
    if status in (403, 404):
        if not probe_sentinel(ctx):
            raise PublishError(
                "无法匿名读取该桶（对照对象也不可读），不是「尚未发布」：HTTP %s" % status,
                EXIT_FORBIDDEN,
            )
        return {"key": step["key"], "url": url, "status": status, "state": "absent"}
    if status == 0:
        raise PublishError("联网读取 %s 失败" % url, EXIT_NETWORK)
    raise PublishError(
        "读取 %s 返回 HTTP %s（既非 200、也非 403/404）" % (url, status), EXIT_NETWORK
    )


def preflight(steps, ctx):
    """在任何 PUT 之前探测全部对象；任一内容冲突立即失败。"""
    states = [classify_remote(step, ctx) for step in steps]
    conflicts = [s["key"] for s in states if s["state"] == "conflict"]
    if conflicts:
        raise PublishError(
            "远端已有同名版本但内容不同，不可变版本禁止覆盖：%s" % ", ".join(conflicts),
            EXIT_CONFLICT,
        )
    return states


def apply_steps(steps, states, ctx):
    """按计划上传缺失对象；identical 幂等跳过；上传后匿名回读校验字节与 sha。"""
    state_by_key = {s["key"]: s["state"] for s in states}
    results = []
    for step in steps:
        if state_by_key[step["key"]] == "identical":
            results.append(
                {
                    "object": step["key"],
                    "state": "identical",
                    "put_status": None,
                    "read_status": 200,
                    "sha256": step["digest"],
                    "bytes": step["bytes"],
                }
            )
            continue
        status, body = OSS.oss_put(
            ctx["bucket"],
            _endpoint(ctx),
            step["key"],
            step["data"],
            ctx["access_key_id"],
            ctx["access_key_secret"],
            visibility=ctx.get("visibility", VISIBILITY),
            content_type=step["content_type"],
        )
        if status not in (200, 201, 204):
            raise PublishError(
                "上传 %s 失败：HTTP %s %s" % (step["key"], status, body[:200]), EXIT_NETWORK
            )
        url = _url(ctx, step["key"])
        read_status, read_body = OSS.anon_get(url, timeout=60)
        if read_status != 200:
            raise PublishError("匿名回读 %s 返回 HTTP %s" % (url, read_status), EXIT_NETWORK)
        if read_body != step["data"] or OSS.sha256_bytes(read_body) != step["digest"]:
            raise PublishError("匿名回读 %s 的字节/sha 不符" % url)
        results.append(
            {
                "object": step["key"],
                "state": "uploaded",
                "put_status": status,
                "read_status": read_status,
                "sha256": step["digest"],
                "bytes": step["bytes"],
            }
        )
    return results


def credentials():
    """只从进程环境变量取凭据；缺失即 FORBIDDEN，绝不打印任何值。"""
    ak = os.environ.get("ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("ACCESS_KEY_SECRET", "").strip()
    if not ak or not sk:
        raise PublishError(
            "缺少环境变量 ACCESS_KEY_ID / ACCESS_KEY_SECRET（不落盘、不打印）",
            EXIT_FORBIDDEN,
        )
    return ak, sk


def emit(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return
    print("状态：%s" % report.get("status"))
    if report.get("destination_prefix"):
        print("目标目录：%s/" % report["destination_prefix"])
    version = report.get("package") or {}
    if version:
        print("包版本：%s（manifest sha256 %s）" % (
            version.get("version"), version.get("manifest_sha256", "")[:12]))
    for step in report.get("upload_plan", []):
        print("  计划 %s (%d 字节, %s)" % (
            step["object"], step["bytes"], step["sha256"][:12]))
    for item in report.get("remote_state", []):
        print("  远端 %s -> %s" % (item["object"], item["state"]))
    for done in report.get("uploaded", []):
        print("  %s %s" % (done["state"], done["object"]))


def main(argv=None) -> int:
    global EXPECTED_VERSION, DESTINATION_PREFIX, DEFAULT_PACKAGE
    parser = argparse.ArgumentParser(
        description="发布 NoahsArk 通用 L2/L3 智能体层包（默认 dry-run，--apply 才上传）"
    )
    parser.add_argument("--apply", action="store_true", help="真正上传（默认只打印计划）")
    parser.add_argument("--dry-run", action="store_true", help="仅打印计划（默认行为）")
    parser.add_argument("--version", default=EXPECTED_VERSION,
                        help="不可变层版本，例如 v1.0.1")
    parser.add_argument(
        "--package-dir", default=None, help="已构建包目录（含 manifest/l2/l3）"
    )
    parser.add_argument("--bucket", default=DEFAULT_BUCKET, help="OSS bucket（默认公开测试桶）")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="OSS endpoint")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)

    if args.apply and args.dry_run:
        print("拒绝执行：--apply 与 --dry-run 不能同时给出", file=sys.stderr)
        return EXIT_USAGE

    if not str(args.version).startswith("v"):
        print("版本必须形如 v1.2.3", file=sys.stderr)
        return EXIT_USAGE
    EXPECTED_VERSION = str(args.version)
    DESTINATION_PREFIX = "noahsark/agent-layers/%s/%s" % (EXPECTED_NODE, EXPECTED_VERSION)
    DEFAULT_PACKAGE = REPO_ROOT / "build" / "noahsark-agent-layers" / EXPECTED_VERSION
    report = {"dry_run": not args.apply}
    package_dir = Path(args.package_dir).expanduser().resolve() if args.package_dir else DEFAULT_PACKAGE
    ctx = {"bucket": args.bucket, "endpoint": args.endpoint, "visibility": VISIBILITY}
    try:
        run_check(package_dir)
        manifest = load_manifest(package_dir)
        steps = build_plan(manifest, package_dir)
        report["package"] = {
            "dir": str(package_dir),
            "node": manifest["node"],
            "version": manifest["version"],
            "manifest_sha256": steps[-1]["digest"],
        }
        report["destination_prefix"] = DESTINATION_PREFIX
        report["upload_plan"] = [
            {
                "object": step["key"],
                "sha256": step["digest"],
                "bytes": step["bytes"],
                "content_type": step["content_type"],
            }
            for step in steps
        ]

        if not args.apply:
            report["status"] = "dry-run"
            emit(report, args.json)
            return EXIT_OK

        ak, sk = credentials()
        ctx["access_key_id"] = ak
        ctx["access_key_secret"] = sk
        states = preflight(steps, ctx)
        report["remote_state"] = [
            {"object": s["key"], "state": s["state"], "status": s["status"]} for s in states
        ]
        results = apply_steps(steps, states, ctx)
        report["uploaded"] = results
        uploaded = any(r["state"] == "uploaded" for r in results)
        report["status"] = "published" if uploaded else "unchanged"
        emit(report, args.json)
        return EXIT_OK
    except PublishError as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        if args.json:
            emit(report, True)
        else:
            print("发布失败：%s" % exc, file=sys.stderr)
        return exc.code
    except Exception as exc:  # noqa: BLE001 - 任何未预期错误都收敛到 FAILED
        report["status"] = "failed"
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        if args.json:
            emit(report, True)
        else:
            print("发布失败：%s" % report["error"], file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
