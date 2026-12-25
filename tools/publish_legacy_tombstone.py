#!/usr/bin/env python3
"""Retire noahsark/agent-rules.json without deleting the historical copy.

The old file is copied to ``noahsark/legacy/agent-rules-<version>.json`` first,
then the root object is replaced by a small tombstone that points readers at
``index.json#agent_instruction_sync``. Default is dry-run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import oss_publish  # noqa: E402

BUCKET = "listenai-test-internal-2"
ENDPOINT = "oss-cn-beijing.aliyuncs.com"
BASE = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark"
ROOT_KEY = "noahsark/agent-rules.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish the deprecated agent-rules.json tombstone")
    parser.add_argument("--apply", action="store_true", help="write to OSS; default dry-run")
    parser.add_argument("--replacement", default="noahsark/index.json#agent_instruction_sync")
    args = parser.parse_args(argv)

    status, body = oss_publish.anon_get(f"{BASE}/agent-rules.json", timeout=30)
    if status != 200:
        print(f"读取旧 agent-rules.json 失败 status={status}", file=sys.stderr)
        return 1
    old = json.loads(body.decode("utf-8"))
    old_version = str(old.get("version") or "unknown")
    legacy_key = f"noahsark/legacy/agent-rules-{old_version}.json"
    tombstone = {
        "schema": "ark.agent-rules.deprecated.v1",
        "status": "deprecated",
        "version": old_version,
        "replacement": args.replacement,
        "message": "agent-rules.json 已废弃，请使用 index.json 的 agent_instruction_sync 同步 L2/L3。",
    }
    print(f"旧版本={old_version} bytes={len(body)}")
    print(f"备份目标={legacy_key}")
    print(json.dumps(tombstone, ensure_ascii=False, indent=2))
    if not args.apply:
        print("dry-run：未写入 OSS")
        return 0

    ak = os.environ.get("ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("ACCESS_KEY_SECRET", "").strip()
    if not ak or not sk:
        print("缺少 ACCESS_KEY_ID / ACCESS_KEY_SECRET", file=sys.stderr)
        return 4
    endpoint = oss_publish.normalize_endpoint(ENDPOINT)
    for key, data, content_type in (
        (legacy_key, body, "application/json; charset=utf-8"),
        (ROOT_KEY, json.dumps(tombstone, ensure_ascii=False, indent=2).encode("utf-8") + b"\n",
         "application/json; charset=utf-8"),
    ):
        put_status, put_body = oss_publish.oss_put(
            BUCKET, endpoint, key, data, ak, sk,
            visibility="public-read", content_type=content_type,
        )
        if put_status not in (200, 201, 204):
            print(f"上传 {key} 失败 status={put_status} {put_body[:200]}", file=sys.stderr)
            return 1
        url = oss_publish.object_url(BUCKET, endpoint, key)
        read_status, read_body = oss_publish.anon_get(url, timeout=30)
        if read_status != 200 or read_body != data:
            print(f"回读校验失败 {key} status={read_status}", file=sys.stderr)
            return 1
        print(f"上传并回读校验通过 {key}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
