"""Tool asset intake, fetch and promotion.

Three roles, one CLI:

* ``asset intake`` runs on the node that owns the file.  It uploads bytes to
  8090 staging (no OSS credentials needed) and submits the metadata packet to
  8091.  The asset stays ``staged`` until a publisher promotes it.
* ``asset fetch`` runs on any node.  It reads ``/v1/tools/{id}``, downloads the
  immutable OSS object, re-computes sha256 and writes it into the task cache.
* ``asset promote`` runs on the publisher node (bszT14).  It pulls the staged
  object from 8090, verifies sha256/bytes, uploads it to the content-addressed
  OSS path, verifies the stored size and flips 8091 to ``published``.

The knowledge service never stores binaries; OSS is the only long-term source.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

DEFAULT_STORAGE_API = os.environ.get("ARK_STORAGE_API", "http://10.11.63.24:8090")
DEFAULT_KNOWLEDGE_API = os.environ.get("ARK_KNOWLEDGE_API", "http://10.11.63.42:8091")
CONTRACT_VERSION = "2.0.0"
CLIENT_VERSION = "2.0.0"
OBJECT_BASE = os.environ.get(
    "ARK_OSS_OBJECT_BASE",
    "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com",
)
DEFAULT_BUCKET = os.environ.get("ARK_OSS_BUCKET", "listenai-test-internal-2")
DEFAULT_ENDPOINT = os.environ.get("ARK_OSS_ENDPOINT", "oss-cn-beijing.aliyuncs.com")


class AssetError(RuntimeError):
    def __init__(self, code: str, message: str, detail: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def _text(value: object) -> str:
    return str(value or "").strip()


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _asset_download_url(entry: dict[str, Any]) -> str:
    oss_key = _text(entry.get("oss_key")).lstrip("/")
    if oss_key:
        return f"{OBJECT_BASE.rstrip('/')}/{oss_key}"
    return _text(entry.get("oss_url"))


def _headers(node: str, token: str = "", knowledge: bool = False) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "X-Ark-Node": node,
        "X-Ark-Contract-Version": CONTRACT_VERSION,
        "X-Ark-Client-Version": CLIENT_VERSION,
        "X-Ark-Client-Id": "ark-node",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if knowledge:
        headers["X-Ark-Actor"] = node
    return headers


def _request(
    api: str,
    method: str,
    path: str,
    *,
    body: object | None = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    data = None
    merged = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        merged["Content-Type"] = "application/json"
    request = urllib.request.Request(api.rstrip("/") + path, data=data, method=method, headers=merged)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, payload if isinstance(payload, dict) else {"value": payload}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {"value": payload}
        code = _text(payload.get("error")) or "http_error"
        raise AssetError(code, f"{method} {path} -> HTTP {exc.code}: {payload.get('message') or code}", payload) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AssetError("network_error", f"{method} {path} failed: {exc}") from exc


def _intake_token(args: Any) -> str:
    for name in ("knowledge_token",):
        value = _text(getattr(args, name, ""))
        if value:
            return value
    env = _text(os.environ.get("ARK_KNOWLEDGE_TOKEN"))
    if env:
        return env
    for candidate in (Path.home() / ".config" / "ark" / "knowledge.token",
                      Path.home() / ".ark" / "knowledge.token"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    return ""


def _storage_token(args: Any) -> str:
    value = _text(getattr(args, "token", ""))
    if value:
        return value
    return _text(os.environ.get("ARK_STORAGE_TOKEN"))


def _node(args: Any) -> str:
    return _text(getattr(args, "node", "")) or socket.gethostname()


def _staging_upload(
    storage_api: str,
    node: str,
    token: str,
    *,
    scope: str,
    key: str,
    data: bytes,
    sha256: str,
    content_type: str,
    timeout: float,
) -> dict:
    headers = _headers(node, token)
    status, created = _request(
        storage_api,
        "POST",
        "/storage/v1/staging",
        body={
            "category": "artifacts",
            "scope": scope,
            "key": key,
            "content_type": content_type,
            "expected_sha256": sha256,
        },
        headers=headers,
        timeout=timeout,
    )
    upload_id = _text(created.get("upload_id"))
    if not upload_id:
        raise AssetError("STAGING_FAILED", "8090 did not return upload_id", created)
    put_headers = dict(headers)
    put_headers["Content-Type"] = content_type
    request = urllib.request.Request(
        storage_api.rstrip("/") + "/storage/v1/staging/" + upload_id,
        data=data,
        method="PUT",
        headers=put_headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=max(timeout, 120.0)) as response:
            put = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        payload = _read_error(exc)
        raise AssetError(
            _text(payload.get("error")) or "STAGING_PUT_FAILED",
            f"staging PUT failed: HTTP {exc.code}",
            payload,
        ) from exc
    if _text(put.get("sha256")).lower() != sha256:
        raise AssetError("SHA256_MISMATCH", "8090 computed a different sha256", put)
    status, final = _request(
        storage_api,
        "POST",
        f"/storage/v1/staging/{upload_id}/finalize",
        body={},
        headers=headers,
        timeout=timeout,
    )
    return {
        "upload_id": upload_id,
        "category": "artifacts",
        "scope": scope,
        "key": key,
        "bytes": put.get("bytes"),
        "sha256": sha256,
        "finalize": final,
    }


def _read_error(exc: urllib.error.HTTPError) -> dict:
    try:
        raw = exc.read().decode("utf-8", "replace")
        payload = json.loads(raw) if raw else {}
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _object_url(storage_api: str, item: dict) -> str:
    category = _text(item.get("category"))
    scope = urllib.parse.quote(_text(item.get("scope")), safe="")
    key = "/".join(urllib.parse.quote(part) for part in _text(item.get("key")).split("/"))
    return f"{storage_api.rstrip('/')}/storage/v1/objects/{category}/{scope}/{key}"


def _download(url: str, headers: dict, destination: Path, timeout: float = 120.0) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    request = urllib.request.Request(url, headers=headers, method="GET")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as stream:
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                digest.update(chunk)
                stream.write(chunk)
                size += len(chunk)
    except urllib.error.HTTPError as exc:
        raise AssetError("DOWNLOAD_FAILED", f"GET {url} -> HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AssetError("network_error", f"GET {url} failed: {exc}") from exc
    return digest.hexdigest(), size



def intake(args: Any) -> dict:
    source = Path(str(getattr(args, "file", ""))).expanduser()
    if not source.is_file():
        raise AssetError("FILE_NOT_FOUND", str(source))
    sha256, size = _sha256_file(source)
    asset_id = _text(getattr(args, "id", "")) or source.stem
    version = _text(getattr(args, "version", "")) or "unversioned"
    kind = _text(getattr(args, "kind", "")) or "tool"
    tier = _text(getattr(args, "tier", "")) or "knowledge"
    usage = _text(getattr(args, "usage", ""))
    if len(usage) < 3:
        raise AssetError("USAGE_REQUIRED", "--usage is required (how to run this asset)")
    node = _node(args)
    scope = _text(getattr(args, "scope", "")) or "tools"
    key = f"tools/{asset_id}/{version}/{source.name}"
    storage_api = _text(getattr(args, "storage_api", "")) or DEFAULT_STORAGE_API
    knowledge_api = _text(getattr(args, "knowledge_api", "")) or DEFAULT_KNOWLEDGE_API
    timeout = float(getattr(args, "timeout", 60.0))
    staging = _staging_upload(
        storage_api,
        node,
        _storage_token(args),
        scope=scope,
        key=key,
        data=source.read_bytes(),
        sha256=sha256,
        content_type="application/octet-stream",
        timeout=timeout,
    )
    packet: dict[str, Any] = {
        "schema": "ark.tool-intake.v1",
        "request_id": f"{node}-{asset_id}-{sha256[:12]}",
        "publish_target": tier,
        "submitted_by": {
            "agent": _text(getattr(args, "agent", "")) or node,
            "issue": _text(getattr(args, "issue", "")),
            "node": node,
        },
        "asset": {
            "id": asset_id,
            "kind": kind,
            "version": version,
            "file": source.name,
            "bytes": size,
            "sha256": sha256,
            "oss_key": f"noahsark/assets/blobs/{sha256[:2]}/{sha256}/{source.name}",
            "usage": usage,
            "platform": _text(getattr(args, "platform", "")),
            "target_chip": _text(getattr(args, "target_chip", "")),
            "interpreter": _text(getattr(args, "interpreter", "")),
            "entrypoint": _text(getattr(args, "entrypoint", "")),
            "dependencies": list(getattr(args, "dependency", None) or []),
            "provenance": {
                "source": _text(getattr(args, "source", "")),
                "issue": _text(getattr(args, "issue", "")),
            },
        },
        "staging": staging,
    }
    approval_by = _text(getattr(args, "approved_by", ""))
    if tier == "burner":
        if not approval_by:
            raise AssetError("APPROVAL_REQUIRED", "publish_target=burner requires --approved-by")
        packet["approval"] = {
            "approved_by": approval_by,
            "approved_at": _text(getattr(args, "approved_at", "")) or "2026-01-01T00:00:00Z",
            "issue": _text(getattr(args, "issue", "")),
        }
    status, body = _request(
        knowledge_api,
        "POST",
        "/v1/tool-intakes",
        body=packet,
        headers=_headers(node, _intake_token(args), knowledge=True),
        timeout=timeout,
    )
    return {
        "schema": "ark.asset-intake-result.v1",
        "ok": status in (200, 201),
        "status": "STAGED",
        "asset_id": asset_id,
        "sha256": sha256,
        "bytes": size,
        "staging": staging,
        "deduplicated": bool(body.get("deduplicated")),
        "existing_asset_id": body.get("existing_asset_id"),
        "tool_intake": body.get("tool_intake"),
    }


def fetch(args: Any) -> dict:
    asset_id = _text(getattr(args, "id", ""))
    if not asset_id:
        raise AssetError("ID_REQUIRED", "--id is required")
    node = _node(args)
    knowledge_api = _text(getattr(args, "knowledge_api", "")) or DEFAULT_KNOWLEDGE_API
    timeout = float(getattr(args, "timeout", 60.0))
    status, entry = _request(
        knowledge_api,
        "GET",
        "/v1/tools/" + urllib.parse.quote(asset_id, safe=""),
        headers=_headers(node, _intake_token(args)),
        timeout=timeout,
    )
    if status != 200:
        raise AssetError("ASSET_NOT_PUBLISHED", asset_id, entry)
    sha256 = _text(entry.get("sha256")).lower()
    url = _asset_download_url(entry)
    dest_root = Path(str(getattr(args, "dest", "") or ".")).expanduser()
    target = dest_root / asset_id / _text(entry.get("version")) / _text(entry.get("file"))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        tmp_file = Path(tmp) / "download.bin"
        actual, size = _download(url, {}, tmp_file, timeout=max(timeout, 120.0))
        if actual != sha256:
            raise AssetError("SHA256_MISMATCH", f"downloaded {actual[:12]} != registry {sha256[:12]}")
        if int(entry.get("bytes") or 0) and size != int(entry["bytes"]):
            raise AssetError("BYTES_MISMATCH", f"downloaded {size} != registry {entry['bytes']}")
        os.replace(tmp_file, target)
    return {
        "schema": "ark.asset-fetch-result.v1",
        "ok": True,
        "asset_id": asset_id,
        "version": entry.get("version"),
        "sha256": sha256,
        "bytes": size,
        "path": str(target),
        "usage": entry.get("usage"),
        "tier": entry.get("tier"),
    }


def promote(args: Any) -> dict:
    asset_id = _text(getattr(args, "id", ""))
    if not asset_id:
        raise AssetError("ID_REQUIRED", "--id is required")
    node = _node(args)
    knowledge_api = _text(getattr(args, "knowledge_api", "")) or DEFAULT_KNOWLEDGE_API
    storage_api = _text(getattr(args, "storage_api", "")) or DEFAULT_STORAGE_API
    timeout = float(getattr(args, "timeout", 60.0))
    status, body = _request(
        knowledge_api,
        "GET",
        "/v1/tool-intakes/" + urllib.parse.quote(asset_id, safe=""),
        headers=_headers(node, _intake_token(args)),
        timeout=timeout,
    )
    if status != 200:
        raise AssetError("INTAKE_NOT_FOUND", asset_id, body)
    record = body.get("tool_intake") or {}
    asset = record.get("asset") or {}
    staging = record.get("staging") or {}
    if not staging:
        raise AssetError("STAGING_MISSING", f"{asset_id} has no staging coordinates")
    sha256 = _text(asset.get("sha256")).lower()
    if record.get("status") == "published":
        return {
            "schema": "ark.asset-promote-result.v1",
            "ok": True,
            "status": "ALREADY_PUBLISHED",
            "asset_id": asset_id,
            "oss_key": asset.get("oss_key"),
            "tool": record,
        }
    with tempfile.TemporaryDirectory() as tmp:
        filename = _text(asset.get("file")) or "asset.bin"
        local = Path(tmp) / filename
        actual, size = _download(
            _object_url(storage_api, staging),
            _headers(node, _storage_token(args)),
            local,
            timeout=max(timeout, 300.0),
        )
        if actual != sha256:
            raise AssetError("SHA256_MISMATCH", f"8090 object {actual[:12]} != intake {sha256[:12]}")
        if int(asset.get("bytes") or 0) and size != int(asset["bytes"]):
            raise AssetError("BYTES_MISMATCH", f"8090 object {size} != intake {asset['bytes']}")
        oss_key = _text(asset.get("oss_key"))
        oss_url = _upload_oss(local, oss_key, timeout=float(getattr(args, "timeout", 60.0)))
    status, published = _request(
        knowledge_api,
        "POST",
        f"/v1/tool-intakes/{urllib.parse.quote(asset_id, safe='')}/publish",
        body={"sha256": sha256, "oss_url": oss_url, "note": _text(getattr(args, "note", ""))},
        headers=_headers(node, _intake_token(args), knowledge=True),
        timeout=timeout,
    )
    if status != 200:
        raise AssetError("PUBLISH_FAILED", asset_id, published)
    return {
        "schema": "ark.asset-promote-result.v1",
        "ok": True,
        "status": "PUBLISHED",
        "asset_id": asset_id,
        "sha256": sha256,
        "bytes": size,
        "oss_key": oss_key,
        "oss_url": oss_url,
        "tool": published.get("tool_intake"),
    }


def _upload_oss(path: Path, oss_key: str, timeout: float = 60.0) -> str:
    ak = _text(os.environ.get("ARK_OSS_ACCESS_KEY_ID")) or _text(os.environ.get("ACCESS_KEY_ID"))
    sk = _text(os.environ.get("ARK_OSS_ACCESS_KEY_SECRET")) or _text(os.environ.get("ACCESS_KEY_SECRET"))
    endpoint = _text(os.environ.get("ARK_OSS_ENDPOINT")) or DEFAULT_ENDPOINT
    bucket_name = _text(os.environ.get("ARK_OSS_BUCKET")) or DEFAULT_BUCKET
    if not ak or not sk:
        raise AssetError("OSS_CREDENTIALS_REQUIRED", "ARK_OSS_ACCESS_KEY_ID/SECRET are not configured")
    try:
        import oss2
    except ImportError as exc:  # pragma: no cover - node runtime provides oss2
        raise AssetError("OSS_SDK_MISSING", "oss2 is not installed") from exc
    bucket = oss2.Bucket(oss2.Auth(ak, sk), endpoint, bucket_name)
    headers = {"x-oss-object-acl": "public-read"}
    if path.stat().st_size >= 8 * 1024 * 1024:
        bucket.put_object_from_file(oss_key, str(path), headers=headers)
    else:
        with path.open("rb") as stream:
            bucket.put_object(oss_key, stream, headers=headers)
    meta = bucket.head_object(oss_key)
    if int(meta.content_length) != path.stat().st_size:
        raise AssetError(
            "OSS_READBACK_MISMATCH",
            f"stored {meta.content_length} != local {path.stat().st_size}",
        )
    return f"{OBJECT_BASE.rstrip('/')}/{oss_key}"


def run(args: Any) -> int:
    handlers = {"intake": intake, "fetch": fetch, "promote": promote}
    handler = handlers.get(str(getattr(args, "asset_command", "")))
    if handler is None:
        raise AssetError("USAGE", "asset requires a subcommand: intake|fetch|promote")
    result = handler(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
