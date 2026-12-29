"""唯一知识上传入口：``ark-node knowledge upload``。

该命令只负责把参数转成稳定协议并调用已存在的 ``lstest`` batch/seal
上传器，然后回读 8091 extraction job。它不创建 candidate，不审核，不
promotion，也不允许回退到 objects/proposal/direct candidate 旧接口。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from . import identity, netcheck, runtime, task_gate, util

PROTOCOL_VERSION = "2.0.0"
MIN_CLIENT_VERSION = "2.0.0"
CONTRACT_VERSION = "2.0.0"
CLIENT_VERSION = "2.0.0"
VENDORED_UPLOADER_FILENAME = "_upload_lstest_patch.py"
VENDORED_UPLOADER_SHA256 = "37a70e5683c4c72e861850f31370c2f7e56c759411ffdde495a3eb1b34099c99"
VENDORED_UPLOADER_SOURCE = "ark-node@vendored-from-lstest-2026-12-17"
VENDORED_COLLECT_FILENAME = "knowledge_collect.py"
VENDORED_COLLECT_SHA256 = "9aac8d0f7049817f4c2a6be4860e4f51b831a0a02e265f6214a5e026a493dadb"
DEFAULT_STORAGE_API = os.environ.get("ARK_STORAGE_API", "http://10.11.63.24:8090")
DEFAULT_KNOWLEDGE_API = os.environ.get("ARK_KNOWLEDGE_API", "http://10.11.63.42:8091")

NA_WORKSPACE = "NA-WORKSPACE-NOT-PROVIDED"
NA_TASK = "NA-TASK-ID-UNLINKED"
NA_RUN = "NA-RUN-ID-NOT-APPLICABLE"
NA_TOPIC = "general"
NA_IP = "NA-DECLARED-IP-NOT-PROVIDED"
NA_SOURCE_KIND = "execution-evidence"
LSTEST_SOURCE_KIND = "execution-evidence"
LSTEST_STAMP_RE = re.compile(r"^\d{12}(?:-\d{2})?$")
TOPIC_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+){0,11}$")
SUBJECT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
JOB_WAIT_SECONDS_DEFAULT = 30.0
JOB_POLL_SECONDS_DEFAULT = 2.0
JOB_POLL_SECONDS_MIN = 0.05


class KnowledgeError(RuntimeError):
    def __init__(self, code: str, detail: str, stage: str = "upload", payload: Any = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.stage = stage
        self.payload = payload

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": False, "code": self.code, "stage": self.stage, "detail": self.detail}
        if self.payload is not None:
            result["payload"] = self.payload
        return result


def _version_tuple(value: str) -> tuple[int, int, int]:
    import re
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(value or ""))
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def _json_url(url: str, timeout: float = 15.0, headers: Optional[dict[str, str]] = None) -> tuple[int, Any]:
    request_headers = {
        "Accept": "application/json",
        "X-Ark-Contract-Version": CONTRACT_VERSION,
        "X-Ark-Client-Version": CLIENT_VERSION,
        "X-Ark-Client-Id": "ark-node",
    }
    request_headers.update(headers or {})
    request = urllib.request.Request(url, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except Exception as exc:  # noqa: BLE001
        raise KnowledgeError("BLOCKED_CAPABILITY_UNAVAILABLE", f"读取服务能力失败：{url}: {exc}", "capability") from exc
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KnowledgeError("BLOCKED_CAPABILITY_UNAVAILABLE", f"服务能力响应不是 JSON：{url}", "capability") from exc


def capability(storage_api: str, knowledge_api: str, timeout: float = 15.0) -> dict[str, Any]:
    """读取 8090/8091 能力声明；两个入口都兼容时才算通过。"""
    storage_url = storage_api.rstrip("/") + "/storage/v1/capabilities"
    try:
        status, payload = _json_url(storage_url, timeout)
    except KnowledgeError:
        status, payload = 404, {}
    if status >= 400 or not isinstance(payload, dict):
        raise KnowledgeError("CLIENT_UPGRADE_REQUIRED", "8090 未声明知识上传协议，禁止回退旧接口", "capability", {"url": storage_url, "status": status})
    protocol = str(payload.get("knowledge_upload_protocol") or payload.get("protocol_version") or "")
    minimum = str(payload.get("min_client_version") or MIN_CLIENT_VERSION)
    if _version_tuple(protocol) < _version_tuple(MIN_CLIENT_VERSION) or _version_tuple(PROTOCOL_VERSION) < _version_tuple(minimum):
        raise KnowledgeError("CLIENT_UPGRADE_REQUIRED", f"客户端协议 {PROTOCOL_VERSION} 低于服务端最低要求 {minimum}", "capability", payload)
    result = {
        "storage": payload,
        "browser": None,
        "source_kinds": payload.get("source_kinds") or [],
        "knowledge_forms": payload.get("knowledge_forms") or [],
        "source_kind_policy_version": payload.get("source_kind_policy_version") or "NA-POLICY-VERSION-NOT-PROVIDED",
        "source_kind_unknown_policy": payload.get("source_kind_unknown_policy") or "NA-UNKNOWN",
        "knowledge_form_unknown_policy": payload.get("knowledge_form_unknown_policy") or "NA-UNKNOWN",
    }
    knowledge_url = knowledge_api.rstrip("/") + "/v1/capabilities"
    try:
        status, browser = _json_url(knowledge_url, timeout)
    except KnowledgeError as exc:
        raise KnowledgeError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            f"8091 能力接口不可达：{knowledge_url}",
            "capability",
            {"url": knowledge_url},
        ) from exc
    if status >= 400 or not isinstance(browser, dict):
        raise KnowledgeError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            f"8091 能力响应不可用：status={status}",
            "capability",
            {"url": knowledge_url, "status": status},
        )
    browser_protocol = str(browser.get("knowledge_upload_protocol") or browser.get("protocol_version") or "")
    browser_minimum = str(browser.get("min_client_version") or MIN_CLIENT_VERSION)
    if not browser_protocol:
        raise KnowledgeError(
            "CLIENT_UPGRADE_REQUIRED",
            "8091 未声明 knowledge_upload_protocol，禁止继续上传",
            "capability",
            {"url": knowledge_url, "payload": browser},
        )
    if _version_tuple(browser_protocol) < _version_tuple(MIN_CLIENT_VERSION) or _version_tuple(PROTOCOL_VERSION) < _version_tuple(browser_minimum):
        raise KnowledgeError(
            "CLIENT_UPGRADE_REQUIRED",
            f"8091 协议 {browser_protocol} 低于客户端要求 {MIN_CLIENT_VERSION}，或客户端 {PROTOCOL_VERSION} 低于服务端最低要求 {browser_minimum}",
            "capability",
            {"url": knowledge_url, "payload": browser},
        )
    result["browser"] = browser
    result["knowledge"] = {
        "knowledge_upload_protocol": browser_protocol,
        "min_client_version": browser_minimum,
        "source_kinds": browser.get("source_kinds") or [],
        "knowledge_forms": browser.get("knowledge_forms") or [],
        "source_kind_policy_version": browser.get("source_kind_policy_version") or "NA-POLICY-VERSION-NOT-PROVIDED",
        "node_auth": browser.get("node_auth") or {},
        "role_actions": browser.get("role_actions") or {},
    }
    return result


def _uploader_sha256(path: Path) -> str:
    """按跨平台规范字节计算上传器指纹：CRLF 归一化为 LF。"""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _raw_sha256(path: Path) -> str:
    """按原始字节计算 gate/tool.log 指纹，不能做换行归一化。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_collector(uploader_path: Path) -> Path:
    """The uploader imports the shared collector as a sibling module; pin it too.

    The collector holds the inventory hash and the upload identity, so an
    unverified copy would let a tampered collector forge dedup/identity.
    """
    collector = uploader_path.resolve().with_name(VENDORED_COLLECT_FILENAME)
    if not collector.is_file():
        raise KnowledgeError(
            "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE",
            f"上传器同级缺少共享收集器 {VENDORED_COLLECT_FILENAME}：{collector}",
            "preflight",
        )
    actual = _uploader_sha256(collector)
    if actual != VENDORED_COLLECT_SHA256:
        raise KnowledgeError(
            "BLOCKED_LSTEST_UPLOADER_INTEGRITY",
            f"共享收集器指纹不符：expected={VENDORED_COLLECT_SHA256} actual={actual}",
            "preflight",
            {"source": VENDORED_UPLOADER_SOURCE, "file": VENDORED_COLLECT_FILENAME},
        )
    return collector


def _bundled_uploader() -> Optional[Path]:
    """返回随 ark-node 包发布的唯一上传器，并校验内容指纹。"""
    path = Path(__file__).resolve().with_name(VENDORED_UPLOADER_FILENAME)
    if not path.is_file():
        return None
    actual = _uploader_sha256(path)
    if actual != VENDORED_UPLOADER_SHA256:
        raise KnowledgeError(
            "BLOCKED_LSTEST_UPLOADER_INTEGRITY",
            f"包内上传器指纹不符：expected={VENDORED_UPLOADER_SHA256} actual={actual}",
            "preflight",
            {"source": VENDORED_UPLOADER_SOURCE},
        )
    _verify_collector(path)
    return path


def _find_uploader() -> Path:
    explicit = os.environ.get("ARK_LSTEST_UPLOADER")
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise KnowledgeError(
                "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE",
                f"ARK_LSTEST_UPLOADER 指向的文件不存在：{path}",
                "preflight",
            )
        _verify_collector(path)
        return path.resolve()
    bundled = _bundled_uploader()
    if bundled is not None:
        return bundled
    candidates: list[Path] = []
    root = os.environ.get("ARK_LSTEST_ROOT")
    if root:
        candidate = Path(root).expanduser() / "scripts" / "upload_lstest_patch.py"
        if not candidate.is_file():
            raise KnowledgeError(
                "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE",
                f"ARK_LSTEST_ROOT 下找不到唯一上传器：{candidate}",
                "preflight",
            )
        candidates.append(candidate)
    here = Path(__file__).resolve()
    for base in [here.parent.parent, *here.parents]:
        candidates.extend([
            base / "repos" / "lstest" / "scripts" / "upload_lstest_patch.py",
            base / "lstest" / "scripts" / "upload_lstest_patch.py",
        ])
    candidates.extend([Path.cwd() / "scripts" / "upload_lstest_patch.py", Path.cwd() / "repos" / "lstest" / "scripts" / "upload_lstest_patch.py"])
    for candidate in candidates:
        if candidate.is_file():
            _verify_collector(candidate)
            return candidate.resolve()
    raise KnowledgeError(
        "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE",
        "ark-node 包内上传器缺失且本地找不到 lstest；请重新安装 ark-node，或设置 ARK_LSTEST_ROOT/ARK_LSTEST_UPLOADER",
        "preflight",
    )


def _runtime_receipt() -> dict[str, Any]:
    """上传前必须取得统一运行时证明；失败时不执行上传。"""
    try:
        return runtime.require(skip_pip=False)
    except runtime.ArkRuntimeError as exc:
        raise KnowledgeError(exc.code, exc.detail, "runtime", exc.as_dict()) from exc


def _knowledge_token(args: argparse.Namespace) -> str:
    """Resolve a read token for 8091 without printing or persisting it."""
    explicit = str(getattr(args, "knowledge_token", "") or "").strip()
    if explicit:
        return explicit
    env_token = str(os.environ.get("ARK_KNOWLEDGE_TOKEN") or "").strip()
    if env_token:
        return env_token
    token_file = str(
        getattr(args, "knowledge_token_file", "")
        or os.environ.get("ARK_KNOWLEDGE_TOKEN_FILE")
        or ""
    ).strip()
    if not token_file:
        for candidate in (
            Path.home() / ".config" / "ark" / "knowledge.token",
            Path.home() / ".ark" / "knowledge.token",
        ):
            if candidate.is_file():
                token_file = str(candidate)
                break
    if not token_file:
        return ""
    path = Path(token_file).expanduser()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return token


def _job_lookup(
    knowledge_api: str,
    batch_id: str,
    timeout: float = 15.0,
    token: str = "",
) -> dict[str, Any]:
    url = knowledge_api.rstrip("/") + "/v1/extraction-jobs?batch_id=" + urllib.parse.quote(batch_id)
    headers = {
        "Accept": "application/json",
        "X-Ark-Contract-Version": CONTRACT_VERSION,
        "X-Ark-Client-Version": CLIENT_VERSION,
        "X-Ark-Client-Id": "ark-node",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        status, payload = _json_url(url, timeout, headers)
    except KnowledgeError as exc:
        return {"ok": False, "status": "DEGRADED", "error": exc.detail}
    if status in (401, 403):
        return {
            "ok": False,
            "status": "BLOCKED_KB_AUTH",
            "http_status": status,
            "payload": payload,
        }
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if isinstance(jobs, list) and jobs:
        job = dict(jobs[0])
        job_id = str(job.get("extraction_job_id") or job.get("job_id") or "").strip()
        if job_id:
            job["job_id"] = job_id
        return {"ok": True, "status": str(job.get("state") or job.get("status") or "QUEUED"), "job": job}
    return {"ok": False, "status": "NO_JOB", "http_status": status, "payload": payload}


def _wait_for_job(
    knowledge_api: str,
    batch_id: str,
    timeout: float = 15.0,
    token: str = "",
    wait_seconds: float = JOB_WAIT_SECONDS_DEFAULT,
    poll_seconds: float = JOB_POLL_SECONDS_DEFAULT,
) -> dict[str, Any]:
    """Poll for an extraction job with a bounded budget.

    Only ``NO_JOB`` is retried.  Auth and degraded-service responses return
    immediately so a bad token or unavailable 8091 is not hidden by retries.
    """
    started = time.monotonic()
    attempts = 0
    budget = max(0.0, float(wait_seconds))
    interval = max(JOB_POLL_SECONDS_MIN, float(poll_seconds))
    while True:
        attempts += 1
        job = _job_lookup(knowledge_api, batch_id, timeout, token=token)
        status = str(job.get("status") or "")
        if job.get("ok") or status != "NO_JOB":
            job["attempts"] = attempts
            job["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return job
        elapsed = time.monotonic() - started
        remaining = budget - elapsed
        if remaining <= 0:
            job["attempts"] = attempts
            job["elapsed_ms"] = int(elapsed * 1000)
            job["wait_seconds"] = budget
            job["poll_seconds"] = interval
            return job
        time.sleep(min(interval, remaining))


def _validate_upload_identity(args: argparse.Namespace) -> tuple[str, str]:
    """Validate caller-controlled identity fields before any network call."""
    topic = str(getattr(args, "topic", None) or NA_TOPIC).strip().lower()
    if not TOPIC_RE.fullmatch(topic):
        raise KnowledgeError(
            "INVALID_TOPIC_SLUG",
            "topic must be a lowercase slug using letters, digits and hyphens (max 128 chars)",
            "preflight",
            {"value": topic, "pattern": TOPIC_RE.pattern},
        )
    subject_key = str(getattr(args, "subject_key", "") or "").strip()
    if subject_key and not SUBJECT_KEY_RE.fullmatch(subject_key):
        raise KnowledgeError(
            "INVALID_SUBJECT_KEY",
            "subject_key contains unsupported characters",
            "preflight",
            {"value": subject_key, "pattern": SUBJECT_KEY_RE.pattern},
        )
    return topic, subject_key


def _parse_upload_output(stdout: str, stderr: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise KnowledgeError("UPLOAD_RECEIPT_MISSING", util.redact((stderr or "").strip())[:1000], "upload")
    decoder = json.JSONDecoder()
    for start in range(len(text)):
        if text[start] not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise KnowledgeError("UPLOAD_RECEIPT_INVALID", util.redact(text)[:1000], "upload")


def _resolve_upload_paths(root: Path, files: list[str]) -> list[Path]:
    """把文件路径解析为绝对路径；拒绝 root 外文件。"""
    base = root.expanduser().resolve()
    resolved_paths: list[Path] = []
    for item in files:
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = base / path
        resolved = path.resolve()
        try:
            rel = resolved.relative_to(base)
        except ValueError as exc:
            raise KnowledgeError(
                "UPLOAD_FILE_OUTSIDE_ROOT",
                f"文件不在 --root 内：{item}",
                "preflight",
                {"root": str(base), "file": str(resolved)},
            ) from exc
        if not rel.parts:
            raise KnowledgeError("UPLOAD_FILE_INVALID", f"--file 不能指向 --root 本身：{item}", "preflight")
        if not resolved.is_file():
            raise KnowledgeError("UPLOAD_FILE_INVALID", f"--file 不存在或不是文件：{item}", "preflight")
        resolved_paths.append(resolved)
    return resolved_paths


def _relative_upload_paths(root: Path, files: list[str]) -> list[str]:
    """把文件路径统一为相对 root 的 POSIX 路径；拒绝 root 外文件。"""
    base = root.expanduser().resolve()
    return [path.relative_to(base).as_posix() for path in _resolve_upload_paths(root, files)]


def _effective_source_kind(args: argparse.Namespace) -> str:
    return str(getattr(args, "source_kind", None) or NA_SOURCE_KIND).strip().lower()


def _is_within(path: Path, base: Path) -> bool:
    try:
        path.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _resolve_evidence_run(args: argparse.Namespace) -> tuple[Path, Path]:
    task_raw = str(getattr(args, "task_dir", "") or "").strip()
    if not task_raw:
        raise KnowledgeError(
            "BLOCKED_LSTEST_GATE",
            "execution-evidence 必须提供 --task-dir；不能用无任务目录的文件直接上传证据",
            "lstest_gate",
        )
    task_dir = Path(task_raw).expanduser().resolve()
    if not task_dir.is_dir():
        raise KnowledgeError("BLOCKED_LSTEST_GATE", f"lstest 任务目录不存在：{task_dir}", "lstest_gate")
    result_root = task_dir / "result"
    if not result_root.is_dir():
        raise KnowledgeError("BLOCKED_LSTEST_GATE", f"任务目录没有 result/：{task_dir}", "lstest_gate")
    run_raw = str(getattr(args, "run_dir", "") or "").strip()
    if run_raw:
        candidate = Path(run_raw).expanduser()
        if not candidate.is_absolute():
            candidate = result_root / candidate
        run_dir = candidate.resolve()
    else:
        runs = [
            item.resolve()
            for item in result_root.iterdir()
            if item.is_dir() and LSTEST_STAMP_RE.fullmatch(item.name)
        ]
        if not runs:
            raise KnowledgeError("BLOCKED_LSTEST_GATE", f"任务目录没有标准运行目录：{result_root}", "lstest_gate")
        run_dir = sorted(runs, key=lambda item: item.name)[-1]
    if run_dir.parent.resolve() != result_root.resolve() or not run_dir.is_dir():
        raise KnowledgeError("BLOCKED_LSTEST_GATE", f"--run-dir 必须是 {result_root} 下的运行目录：{run_dir}", "lstest_gate")
    task_arg = str(getattr(args, "task", "") or "").strip()
    if task_arg and task_arg != task_dir.name:
        raise KnowledgeError("BLOCKED_LSTEST_GATE", f"--task={task_arg} 与任务目录名 {task_dir.name} 不一致", "lstest_gate")
    run_arg = str(getattr(args, "run", "") or "").strip()
    if run_arg and run_arg != run_dir.name:
        raise KnowledgeError("BLOCKED_LSTEST_GATE", f"--run={run_arg} 与运行目录名 {run_dir.name} 不一致", "lstest_gate")
    if not task_arg:
        args.task = task_dir.name
    if not run_arg:
        args.run = run_dir.name
    return task_dir, run_dir


def _find_lstest_root(args: argparse.Namespace, task_dir: Path | None = None) -> Path:
    explicit = str(getattr(args, "lstest_root", "") or "").strip()
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_root = str(os.environ.get("LSTEST_ROOT") or "").strip()
    if env_root:
        candidates.append(Path(env_root))
    bases: list[Path] = [Path(__file__).resolve().parents[2], Path.cwd(), Path.home()]
    if task_dir is not None:
        bases.insert(0, task_dir)
        bases.extend(task_dir.parents)
    for base in bases:
        candidates.extend((
            base / "repos" / "lstest",
            base / "lstest",
            base / ".codex" / "skills" / "lstest",
            base / ".config" / "opencode" / "skills" / "lstest",
        ))
    seen: set[str] = set()
    for candidate in candidates:
        try:
            root = candidate.expanduser().resolve()
        except OSError:
            continue
        key = str(root).lower()
        if key in seen:
            continue
        seen.add(key)
        if (root / "scripts" / "finish_gate.py").is_file() and (root / "scripts" / "verify_evidence.py").is_file():
            return root
    raise KnowledgeError(
        "BLOCKED_LSTEST_GATE",
        "找不到 lstest 仓库；请设置 LSTEST_ROOT 或传 --lstest-root <lstest 根目录>",
        "lstest_gate",
    )


def _run_lstest_json(script: Path, argv: list[str], root: Path, timeout: float) -> tuple[int, dict[str, Any]]:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    rc, stdout, stderr = util.run_cmd(
        [sys.executable, str(script), *argv],
        timeout=timeout,
        cwd=str(root),
        env=env,
    )
    if rc in (124, 126, 127):
        raise KnowledgeError("BLOCKED_LSTEST_GATE", util.redact((stderr or stdout).strip())[:1200], "lstest_gate")
    try:
        payload = _parse_upload_output(stdout, stderr)
    except KnowledgeError as exc:
        raise KnowledgeError(
            "BLOCKED_LSTEST_GATE",
            f"lstest 命令未返回 JSON：{script.name}: {util.redact((stderr or stdout).strip())[:1200]}",
            "lstest_gate",
            {"script": str(script), "exit_code": rc},
        ) from exc
    return rc, payload


def _gate_record_problems(task_dir: Path, run_dir: Path) -> tuple[list[str], dict[str, Any]]:
    path = run_dir / "gate.json"
    if not path.is_file():
        return ["缺少 gate.json：上传前必须运行 finish_gate --write"], {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["gate.json 不是合法 JSON"], {}
    problems: list[str] = []
    if not payload.get("ok"):
        codes = ", ".join(str(item.get("code", "?")) for item in payload.get("errors") or [])
        problems.append(f"gate 未通过（{codes or 'unknown'}），不得上传证据")
    expected = str(payload.get("tool_log_sha256") or "").strip()
    actual = _raw_sha256(run_dir / "tool.log") if (run_dir / "tool.log").is_file() else ""
    if not expected:
        problems.append("gate.json 缺少 tool_log_sha256")
    elif actual != expected:
        problems.append("tool.log 在门禁通过后被修改，必须重跑 finish_gate --write")
    if str(payload.get("task_id") or "") != task_dir.name:
        problems.append(f"gate.task_id={payload.get('task_id')!r} 与任务目录名不一致")
    if str(payload.get("run") or "") != run_dir.name:
        problems.append(f"gate.run={payload.get('run')!r} 与运行目录名不一致")
    return problems, payload


def _merge_lstest_checks(raw: str, gate: Optional[dict[str, Any]]) -> str:
    if gate is None:
        return raw
    try:
        checks = json.loads(raw) if str(raw).strip() else {}
    except ValueError:
        checks = {"client_checks_raw": util.redact(str(raw))[:2000]}
    if not isinstance(checks, dict):
        checks = {"client_checks": checks}
    checks["lstest_gate"] = {
        "ok": gate.get("ok"),
        "task_id": gate.get("task_id"),
        "run": gate.get("run"),
        "gate_sha256": gate.get("gate_sha256"),
        "finish_gate_ok": (gate.get("finish_gate") or {}).get("ok"),
        "result_audit_ok": (gate.get("result_audit") or {}).get("ok"),
        "verify_evidence_ok": (gate.get("verify_evidence") or {}).get("ok"),
    }
    return json.dumps(checks, ensure_ascii=False, sort_keys=True)


def _preflight_execution_evidence(args: argparse.Namespace, files: list[Path]) -> Optional[dict[str, Any]]:
    """执行证据上传前强制跑 lstest 三层门禁，失败不发起网络上传。"""
    if _effective_source_kind(args) != LSTEST_SOURCE_KIND:
        return None
    task_dir, run_dir = _resolve_evidence_run(args)
    try:
        task_report = task_gate.require_task(task_dir, require_lstest=True, require_knowledge=True)
    except task_gate.TaskGateError as exc:
        raise KnowledgeError(exc.code, exc.detail, "task_gate", exc.as_dict()) from exc
    if not files:
        raise KnowledgeError("BLOCKED_LSTEST_GATE", "execution-evidence 至少需要一个运行产物 --file", "lstest_gate")
    for path in files:
        if not _is_within(path, run_dir):
            raise KnowledgeError(
                "BLOCKED_LSTEST_GATE",
                f"execution-evidence 文件必须位于本次运行目录 {run_dir}：{path}",
                "lstest_gate",
            )
    gate_path = (run_dir / "gate.json").resolve()
    if gate_path not in [path.resolve() for path in files]:
        files.append(gate_path)
    gate_problems, gate_payload = _gate_record_problems(task_dir, run_dir)
    report: dict[str, Any] = {
        "ok": False,
        "task_gate": task_report,
        "task_dir": str(task_dir),
        "run_dir": str(run_dir),
        "task_id": task_dir.name,
        "run": run_dir.name,
        "gate_file": str(gate_path),
        "gate_sha256": _raw_sha256(gate_path) if gate_path.is_file() else "",
        "gate_task_id": gate_payload.get("task_id"),
        "gate_run": gate_payload.get("run"),
        "blockers": list(gate_problems),
    }
    if gate_problems:
        raise KnowledgeError("BLOCKED_LSTEST_GATE", "; ".join(gate_problems), "lstest_gate", report)
    lstest_root = _find_lstest_root(args, task_dir)
    timeout = max(30.0, float(getattr(args, "timeout", 20.0) * 6))
    report["lstest_root"] = str(lstest_root)

    finish_rc, finish_payload = _run_lstest_json(
        lstest_root / "scripts" / "finish_gate.py",
        ["--task-dir", str(task_dir), "--run", run_dir.name, "--repo-root", str(lstest_root.parent), "--json"],
        lstest_root,
        timeout,
    )
    report["finish_gate"] = {
        "ok": bool(finish_payload.get("ok")),
        "exit_code": finish_rc,
        "errors": finish_payload.get("errors") or [],
        "warnings": finish_payload.get("warnings") or [],
    }
    if not finish_payload.get("ok"):
        report["blockers"].append("finish_gate 未通过")

    audit_rc, audit_payload = _run_lstest_json(
        lstest_root / "scripts" / "lstest.py",
        ["result", "audit", "--run-dir", str(run_dir), "--json"],
        lstest_root,
        timeout,
    )
    report["result_audit"] = {
        "ok": bool(audit_payload.get("root_ok")),
        "exit_code": audit_rc,
        "violations": audit_payload.get("violations") or [],
    }
    if not audit_payload.get("root_ok"):
        report["blockers"].append("result audit 未通过")

    verify_rc, verify_payload = _run_lstest_json(
        lstest_root / "scripts" / "verify_evidence.py",
        ["--run-dir", str(run_dir), "--task-dir", str(task_dir), "--json"],
        lstest_root,
        timeout,
    )
    report["verify_evidence"] = {
        "ok": bool(verify_payload.get("ok")),
        "exit_code": verify_rc,
        "problems": verify_payload.get("problems") or [],
    }
    if not verify_payload.get("ok"):
        report["blockers"].append("verify_evidence 未通过")

    report["ok"] = not report["blockers"]
    if not report["ok"]:
        raise KnowledgeError("BLOCKED_LSTEST_GATE", "; ".join(report["blockers"]), "lstest_gate", report)
    return report


def _tool_registry_paths(root: Path) -> list[Path]:
    """Locate tool registries without assuming a single workspace layout."""
    candidates: list[Path] = []
    for item in os.environ.get("ARK_TOOL_REGISTRIES", "").split(os.pathsep):
        if item.strip():
            candidates.append(Path(item.strip()).expanduser())
    bases = [root, *root.parents, Path.cwd(), *Path.cwd().parents]
    for base in bases:
        candidates.append(base / "repos" / "burner" / "assets" / "manifest.json")
        candidates.append(base / "contracts" / "knowledge" / "tool-registry.json")
    paths: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        paths.append(resolved)
    return paths


def _reject_registered_tools(root: Path, file_paths: list[Path], source_kind: str) -> None:
    """Refuse to re-upload bytes that are already a registered tool asset.

    Tool identity is sha256, not the file name. A task that fetched an asset
    must reference it through ``tool_refs``; copying it back into the evidence
    batch would create a second blob and break provenance.
    """
    if str(source_kind or "").strip() != "execution-evidence":
        return
    registries = _tool_registry_paths(root)
    if not registries:
        return
    index: dict[str, tuple[str, str]] = {}
    for registry in registries:
        try:
            payload = json.loads(registry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for asset in payload.get("assets") or []:
            digest = str(asset.get("sha256") or "").lower()
            if not digest:
                continue
            index.setdefault(
                digest,
                (str(asset.get("id") or ""), str(asset.get("tier") or "")),
            )
    if not index:
        return
    for path in file_paths:
        try:
            if path.stat().st_size < 1024:
                continue
            digest = _raw_sha256(path)
        except OSError:
            continue
        hit = index.get(digest)
        if not hit:
            continue
        raise KnowledgeError(
            "ASSET_ALREADY_REGISTERED",
            f"{path.name} 与已登记资产 {hit[0]}（tier={hit[1] or 'unset'}）字节一致；"
            "不要重复上传工具，改用 tool_refs 引用 asset_id/sha256/oss_key",
            "tool_registry",
        )


def _is_contract_stale(detail: str) -> bool:
    stale_codes = (
        "knowledge_client_update_required", "knowledge_upload_path_retired",
        "proposal_deprecated", "promotion_state_api_retired",
        "review_decision_api_retired",
    )
    return any(code in detail for code in stale_codes) or any(
        f"[{status} " in detail for status in ("426", "409", "410")
    )


def _receipt_links(receipt: dict[str, Any]) -> dict[str, Any]:
    """Machine-readable receipt chain: provenance -> inventory -> batch."""
    return {
        "group_id": str(receipt.get("group_id") or ""),
        "batch_id": str(receipt.get("batch_id") or ""),
        "snapshot_id": str(receipt.get("snapshot_id") or ""),
        "version": str(receipt.get("version") or ""),
        "inventory_sha256": str(receipt.get("inventory_sha256") or ""),
        "source_links": receipt.get("source_links") or [],
        "provenance": receipt.get("provenance") or {},
    }


def _link_job_to_receipt(receipt: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Join the upload receipt to the extraction job and verify they agree."""
    job_data = job.get("job") if isinstance(job.get("job"), dict) else {}
    links = _receipt_links(receipt)
    job_batch = str(job_data.get("batch_id") or "").strip()
    receipt_batch = links["batch_id"]
    mismatch = bool(job_batch and receipt_batch and job_batch != receipt_batch)
    return {
        "linked": bool(job.get("ok")) and not mismatch,
        "batch_id": receipt_batch,
        "job_batch_id": job_batch or "",
        "extraction_job_id": str(job_data.get("job_id") or ""),
        "inventory_sha256": links["inventory_sha256"],
        "version": links["version"],
        "group_id": links["group_id"],
        "source_links": links["source_links"],
    }


def upload(args: argparse.Namespace) -> dict[str, Any]:
    """执行一次 batch/seal 上传，并回读 job；返回机器可读回执。"""
    topic, subject_key = _validate_upload_identity(args)
    dry_run = bool(getattr(args, "dry_run", False))
    from . import runtime as _runtime, session_guard
    client_freshness = _runtime.client_freshness()
    session_state = session_guard.check(
        session_guard.resolve_key({"session_id": str(getattr(args, "session_id", "") or "")})
    )
    if not dry_run:
        if session_state.get("stale"):
            raise KnowledgeError(
                "BLOCKED_SESSION_STALE",
                str(session_state.get("detail") or "会话在体系更新前启动，请新开会话"),
                "freshness",
                {"session_state": session_state},
            )
        if not client_freshness.get("ok", True):
            raise KnowledgeError(
                str(client_freshness.get("code") or "BLOCKED_CLIENT_STALE"),
                "; ".join(client_freshness.get("problems") or ["运行时与 index runtime_lock 不一致"]),
                "freshness",
                {"client_freshness": client_freshness},
            )
    root = Path(getattr(args, "root", ".")).expanduser().resolve()
    recursive = bool(getattr(args, "recursive", False))
    file_paths = _resolve_upload_paths(root, list(getattr(args, "files", None) or []))
    lstest_gate = _preflight_execution_evidence(args, file_paths)
    _reject_registered_tools(root, file_paths, getattr(args, "source_kind", ""))
    files = [path.relative_to(root).as_posix() for path in file_paths]
    uploader = _find_uploader()
    storage_api = str(getattr(args, "api", None) or DEFAULT_STORAGE_API).rstrip("/")
    identity_info = identity.resolve(
        hostname=getattr(args, "hostname", None),
        storage_api=storage_api,
    )
    node = str(getattr(args, "node", None) or "").strip() or identity_info["node_id"]
    hostname = str(identity_info.get("hostname") or identity.NA_HOSTNAME).strip() or identity.NA_HOSTNAME
    declared_ip = str(getattr(args, "ip", None) or identity_info.get("primary_ip") or NA_IP).strip() or NA_IP
    knowledge_api = str(getattr(args, "knowledge_api", None) or DEFAULT_KNOWLEDGE_API).rstrip("/")
    network_receipt = None
    if not dry_run and not getattr(args, "skip_capability_check", False):
        try:
            network_receipt = netcheck.assert_ready(
                netcheck.check(
                    storage_api=storage_api,
                    knowledge_api=knowledge_api,
                    timeout=min(3.0, float(getattr(args, "timeout", 20.0))),
                    services=("storage", "knowledge"),
                )
            )
        except netcheck.NetcheckError as exc:
            raise KnowledgeError(exc.code, exc.detail, "netcheck", exc.result) from exc
    knowledge_token = "" if dry_run else _knowledge_token(args)
    runtime_receipt = None if dry_run else _runtime_receipt()
    capability_receipt = None
    if not dry_run and not getattr(args, "skip_capability_check", False):
        capability_receipt = capability(storage_api, knowledge_api, float(getattr(args, "timeout", 20.0)))
    out_path = Path(args.out).expanduser() if getattr(args, "out", None) else None
    checks = _merge_lstest_checks(getattr(args, "checks", "{}") or "{}", lstest_gate)
    uploader_out: Path | None = None
    cmd = [sys.executable, str(uploader)]
    mappings = [
        ("--api", storage_api), ("--node", node), ("--hostname", hostname),
        ("--workspace", getattr(args, "workspace", None) or NA_WORKSPACE),
        ("--task", getattr(args, "task", None) or NA_TASK), ("--run", getattr(args, "run", None) or NA_RUN),
        ("--topic", topic), ("--scope-type", getattr(args, "scope_type", None) or "RUN"),
        ("--subject-key", subject_key), ("--group-id", getattr(args, "group_id", "") or ""),
        ("--agent-id", getattr(args, "agent_id", "") or ""),
        ("--session-id", getattr(args, "session_id", "") or ""), ("--actor-type", getattr(args, "actor_type", "") or ""),
        ("--ip", declared_ip), ("--source-kind", getattr(args, "source_kind", None) or NA_SOURCE_KIND),
        ("--knowledge-form", getattr(args, "knowledge_form", "") or "generic"),
        ("--sensitivity", getattr(args, "sensitivity", "") or "internal"),
        ("--language", getattr(args, "language", "") or "zh-CN"),
        ("--declared-verification", getattr(args, "declared_verification", "") or "to-validate"),
        ("--base-commit", getattr(args, "base_commit", "") or ""), ("--base-version", getattr(args, "base_version", "") or ""),
        ("--checks", checks), ("--log-sample", getattr(args, "log_sample", "") or ""),
        ("--log-sample-note", getattr(args, "log_sample_note", "") or ""), ("--source-ref", getattr(args, "source_ref", "") or ""),
        ("--skill-name", getattr(args, "skill_name", "") or ""), ("--root", str(root)),
        ("--max-retries", getattr(args, "max_retries", "")),
    ]
    token = str(getattr(args, "token", "") or os.environ.get("ARK_STORAGE_TOKEN") or "").strip()
    if token:
        mappings.append(("--token", token))
    if getattr(args, "allow_sensitive", False):
        cmd.append("--allow-sensitive")
    for flag, value in mappings:
        if value == "":
            continue
        cmd.extend([flag, str(value)])
    for item in files:
        cmd.extend(["--file", item])
    if recursive:
        cmd.append("--recursive")
        for item in getattr(args, "include_subtrees", None) or []:
            cmd.extend(["--include-subtree", str(item)])
        for item in getattr(args, "excludes", None) or []:
            cmd.extend(["--exclude", str(item)])
    if getattr(args, "dry_run", False):
        cmd.append("--dry-run")
    if out_path is not None and not getattr(args, "dry_run", False):
        temp_dir = out_path.parent if out_path.parent.exists() else root
        fd, temp_name = tempfile.mkstemp(prefix=".ark-node-upload-", suffix=".json", dir=str(temp_dir))
        os.close(fd)
        uploader_out = Path(temp_name)
        cmd.extend(["--out", str(uploader_out)])
    rc, stdout, stderr = util.run_cmd(cmd, timeout=float(getattr(args, "timeout", 120.0) * 6), cwd=str(root))
    if uploader_out is not None:
        try:
            uploader_out.unlink()
        except OSError:
            pass
    if rc != 0:
        detail = util.redact((stderr or stdout).strip())
        if _is_contract_stale(detail):
            raise KnowledgeError(
                "BLOCKED_CONTRACT_UPDATE_REQUIRED",
                "服务端拒绝旧协议或旧路径：先同步最新 OSS 体系，只重试一次；仍失败即停止。原始错误：" + detail[:1200],
                "contract",
                {"raw": detail[:2000]},
            )
        raise KnowledgeError("UPLOAD_FAILED", detail[:1500], "upload")
    receipt = _parse_upload_output(stdout, stderr)
    result: dict[str, Any] = {
        "ok": True,
        "state": "UPLOADED",
        "upload_state": "UPLOADED",
        "upload_ok": True,
        "complete": False,
        "node_id": node,
        "hostname": hostname,
        "primary_ip": declared_ip,
        "ip_addresses": identity_info.get("ip_addresses") or [],
        "ip_source": identity_info.get("ip_source") or "NAVS",
        "protocol_version": PROTOCOL_VERSION,
        "uploader": str(uploader),
        "runtime": runtime_receipt,
        "network": network_receipt,
        "capability": capability_receipt,
        "lstest_gate": lstest_gate,
        "client_freshness": client_freshness,
        "session_state": session_state,
        **{key: receipt.get(key) for key in ("group_id", "group_key", "workspace", "task_id", "topic", "node_scope", "batch_id", "trace_id", "snapshot_id", "snapshot_sha256", "file_count", "total_bytes", "changes", "blobs", "manifest")},
    }
    result["upload_receipt"] = _receipt_links(receipt)
    result["inventory_sha256"] = result["upload_receipt"]["inventory_sha256"]
    result["knowledge_version"] = result["upload_receipt"]["version"]
    result["source_links"] = result["upload_receipt"]["source_links"]
    result["provenance"] = result["upload_receipt"]["provenance"]
    if dry_run:
        result["state"] = "DRY_RUN"
        result["upload_state"] = "DRY_RUN"
        result["upload_ok"] = False
        result["manifest_preview"] = receipt
        if out_path is not None:
            util.atomic_write_json(out_path, result)
        return result
    batch_id = str(receipt.get("batch_id") or "").strip()
    if not batch_id:
        raise KnowledgeError("UPLOAD_RECEIPT_INCOMPLETE", "上传回执缺少 batch_id", "upload", receipt)
    job = _wait_for_job(
        knowledge_api,
        batch_id,
        float(getattr(args, "timeout", 20.0)),
        token=knowledge_token,
        wait_seconds=float(getattr(args, "job_wait_seconds", JOB_WAIT_SECONDS_DEFAULT)),
        poll_seconds=float(getattr(args, "job_poll_seconds", JOB_POLL_SECONDS_DEFAULT)),
    )
    result["extraction_job"] = job
    result["job_state"] = job.get("status")
    result["extraction_state"] = job.get("status")
    result["extraction_ok"] = bool(job.get("ok"))
    result["receipt_job_link"] = _link_job_to_receipt(receipt, job)
    result["knowledge_auth"] = {
        "token_present": bool(knowledge_token),
        "mode": "token" if knowledge_token else "anonymous",
    }
    result["job_wait_elapsed_ms"] = job.get("elapsed_ms", 0)
    result["job_wait_attempts"] = job.get("attempts", 0)
    job_data = job.get("job") if isinstance(job.get("job"), dict) else {}
    if job_data.get("job_id"):
        result["extraction_job_id"] = job_data["job_id"]
    if not job.get("ok"):
        result["state"] = "PARTIAL"
        result["complete"] = False
        result["blocking_stage"] = "extraction_job_read"
        job_status = str(job.get("status") or "")
        if job_status == "BLOCKED_KB_AUTH":
            result["code"] = "BLOCKED_KB_AUTH"
        elif job_status == "DEGRADED":
            result["code"] = "EXTRACTION_JOB_QUERY_DEGRADED"
        elif float(getattr(args, "job_wait_seconds", JOB_WAIT_SECONDS_DEFAULT)) > 0:
            result["code"] = "EXTRACTION_JOB_TIMEOUT"
        else:
            result["code"] = "EXTRACTION_JOB_NOT_FOUND"
        result["message_zh"] = "文件已上传并封存，但 8091 未找到 extraction job；不能宣称已进入提炼。"
    elif not result["receipt_job_link"]["linked"]:
        result["state"] = "PARTIAL"
        result["complete"] = False
        result["blocking_stage"] = "extraction_job_link"
        result["code"] = "EXTRACTION_JOB_BATCH_MISMATCH"
        result["message_zh"] = (
            "8091 返回的 extraction job 与上传回执的 batch 不一致；不能把提炼任务记到别的批次上。"
        )
    else:
        result["state"] = "QUEUED"
        result["complete"] = True
    if result.get("code") == "BLOCKED_KB_AUTH":
        result["message_zh"] = (
            "\u6587\u4ef6\u5df2\u4e0a\u4f20\u5e76\u5c01\u5b58\uff0c\u4f46 8091 \u56de\u8bfb\u9274\u6743\u5931\u8d25\uff1b"
            "\u8bf7\u540c\u6b65\u6700\u65b0 ark-node\uff08\u53d7\u4fe1\u8282\u70b9\u514d token\uff09\u6216\u914d\u7f6e "
            "ARK_KNOWLEDGE_TOKEN_FILE\uff0c\u4e0d\u80fd\u5ba3\u79f0\u5df2\u8fdb\u5165\u63d0\u70bc\u3002"
        )
    return result


def _write_receipt_if_requested(args: argparse.Namespace, result: dict[str, Any]) -> None:
    if not getattr(args, "out", None):
        return
    util.atomic_write_json(Path(args.out).expanduser(), result)


def run(args: argparse.Namespace) -> int:
    try:
        if getattr(args, "knowledge_command", None) == "preflight":
            from . import knowledge_preflight
            return knowledge_preflight.run_cli(args)
        if getattr(args, "knowledge_command", None) == "discover":
            from . import discovery
            return discovery.run(args)
        if getattr(args, "knowledge_command", None) != "upload":
            util.emit({"ok": False, "code": "KNOWLEDGE_COMMAND_UNKNOWN"})
            return util.EXIT_USAGE
        result = upload(args)
    except KnowledgeError as exc:
        result = exc.as_dict()
        _write_receipt_if_requested(args, result)
        util.emit(result)
        return util.EXIT_FAIL
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "code": "UPLOAD_UNHANDLED", "detail": util.redact(str(exc))}
        _write_receipt_if_requested(args, result)
        util.emit(result)
        return util.EXIT_FAIL
    _write_receipt_if_requested(args, result)
    util.emit(result)
    return util.EXIT_OK if result.get("ok") else util.EXIT_FAIL
