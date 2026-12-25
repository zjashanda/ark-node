"""Task registration and H1/H2 gates for node executors.

Every accepted execution request must have a task directory with a
``task.json`` and ``plan.md`` before any device action happens.  Execution
evidence uploads additionally require ``execution_framework=lstest`` so a
temporary script cannot be uploaded as if it were a formal lstest run.

The module is deliberately standard-library only.  It creates directories and
receipts, and it never fabricates evidence or gate results.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

TASK_SCHEMA = "ark.task.v1"
RECEIPT_SCHEMA = "ark.task-create.v1"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FRAMEWORKS = ("lstest",)
CONTEXTS = ("platform_agent", "local_session")
NA_ISSUE = "NA-ISSUE-NOT-PROVIDED"
NA_LOCAL_TASK = "NA-LOCAL-TASK-NOT-PROVIDED"
REQUIRED_DIRS = ("work", "logs", "result", "receipts", "assets")


class TaskGateError(RuntimeError):
    def __init__(self, code: str, detail: str, report: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.report = report or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "detail": self.detail, **self.report}


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def resolve_task_root(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = str(os.environ.get("ARK_TASK_ROOT") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    from . import util
    return (util.workspace_root() / "tasks").resolve()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _plan_template(task_id: str, issue_id: str, context: str, title: str) -> str:
    return f"""# {task_id} 执行计划

- 任务号：{task_id}
- 来源：{issue_id}
- 上下文：{context}
- 标题：{title or task_id}
- 创建时间：{_now()}

## 目标

（写清本次需求、验收条件和停止条件。）

## 方案

（写清步骤、工具、profile、端口映射和风险。）

## 状态

| 阶段 | 状态 | 证据 |
|---|---|---|
| 需求确认 | TODO | |
| 开发方案 | TODO | |
| 执行验证 | TODO | |
| 收尾门禁 | TODO | |

## 证据

- 结果目录：`result/<YYYYmmddHHMM>/`
- `gate.json`：待生成
- 知识回执：待生成

## 备注

- H1：接受需求先建任务目录和本文件。
- H2：测试、压测、OTA、烧录、串口验证必须使用 lstest 和项目 profile。
"""


def client_freshness(index_uri: str = "") -> dict[str, Any]:
    """Record local runtime/index freshness without performing device actions.

    An explicit ``index_uri`` (or ``ARK_INDEX_URI``) is fetched; otherwise the
    last cached index snapshot is used.  A stale runtime is fail-closed for
    platform tasks; a missing snapshot is reported as UNKNOWN and recorded.
    """
    from . import runtime as _runtime
    source = str(index_uri or os.environ.get("ARK_INDEX_URI") or "").strip()
    index = None
    if source:
        try:
            index, _, _ = _runtime.load_index_source(source, timeout=15.0)
        except Exception as exc:  # noqa: BLE001 - fail closed with a stable code
            return {
                "schema": _runtime.SCHEMA_CLIENT_FRESHNESS,
                "ok": False,
                "status": "UNREACHABLE",
                "code": "BLOCKED_INDEX_UNREACHABLE",
                "detail": f"{type(exc).__name__}: {exc}",
                "source": source,
                "index_version": None,
                "problems": [],
                "blockers": [],
            }
    report = _runtime.client_freshness(index)
    report["source"] = source or "snapshot"
    return report


def _session_state() -> dict[str, Any]:
    from . import session_guard
    return session_guard.check(session_guard.resolve_key())


def create_task(
    task_id: str,
    *,
    root: str | Path | None = None,
    issue_id: str = "",
    context: str = "local_session",
    title: str = "",
    execution_framework: str = "lstest",
    force: bool = False,
    index_uri: str = "",
) -> dict[str, Any]:
    """Create a task directory and its registration record.

    ``force`` only repairs a missing/invalid registration; it never deletes
    task evidence.  Existing ``plan.md`` is preserved.
    """
    task_id = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(task_id):
        raise TaskGateError("BLOCKED_TASK_ID_INVALID", "任务号必须是 1-64 位字母数字、点、下划线或短横线")
    context_value = str(context or "local_session").strip()
    if context_value not in CONTEXTS:
        raise TaskGateError("BLOCKED_TASK_CONTEXT_INVALID", f"context 必须是 {', '.join(CONTEXTS)}")
    framework = str(execution_framework or "lstest").strip().lower()
    if framework not in FRAMEWORKS:
        raise TaskGateError("BLOCKED_LSTEST_REQUIRED", f"execution_framework 必须是 {', '.join(FRAMEWORKS)}")
    issue = str(issue_id or "").strip()
    if not issue:
        issue = f"LOCAL-{task_id}" if context_value == "local_session" else NA_ISSUE
    if context_value == "platform_agent" and issue == NA_ISSUE:
        raise TaskGateError("BLOCKED_TASK_ISSUE_MISSING", "平台智能体创建任务必须提供 --issue-id")

    freshness = client_freshness(index_uri)
    session_state = _session_state()
    if context_value == "platform_agent":
        if freshness.get("status") == "UNREACHABLE":
            raise TaskGateError(
                str(freshness.get("code") or "BLOCKED_INDEX_UNREACHABLE"),
                str(freshness.get("detail") or "index 不可读取，不能证明运行时新鲜度"),
                {"client_freshness": freshness},
            )
        if freshness.get("status") == "STALE":
            raise TaskGateError(
                "BLOCKED_CLIENT_STALE",
                "; ".join(freshness.get("problems") or ["运行时与 index runtime_lock 不一致"]),
                {"client_freshness": freshness},
            )
        if session_state.get("stale"):
            raise TaskGateError(
                "BLOCKED_SESSION_STALE",
                str(session_state.get("detail") or "会话在体系更新前启动，请新开会话"),
                {"session_state": session_state},
            )

    task_root = resolve_task_root(root)
    task_dir = (task_root / task_id).resolve()
    if task_dir.parent != task_root:
        raise TaskGateError("BLOCKED_TASK_PATH", f"任务目录越界：{task_dir}")
    task_json = task_dir / "task.json"
    if task_json.is_file() and not force:
        raise TaskGateError("BLOCKED_TASK_EXISTS", f"任务已存在：{task_dir}；如需修复注册请加 --force")
    try:
        task_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        from . import util as _util
        raise TaskGateError(
            "BLOCKED_WORKDIR_POLICY",
            f"任务根不可写：{task_root}（来源 {_util.workspace_root_source()}，原因 {error}）；"
            f"{_util.path_advice()}，或显式传 --root",
            {
                "task_root": str(task_root),
                "workspace_root_source": _util.workspace_root_source(),
                "workspace_config": str(_util.workspace_config_path()),
            },
        ) from error
    for name in REQUIRED_DIRS:
        (task_dir / name).mkdir(parents=True, exist_ok=True)
    plan = task_dir / "plan.md"
    if not plan.is_file():
        plan.write_text(_plan_template(task_id, issue, context_value, title), encoding="utf-8")
    record: dict[str, Any] = {
        "schema": TASK_SCHEMA,
        "task_id": task_id,
        "issue_id": issue,
        "local_task_id": task_id if context_value == "local_session" else NA_LOCAL_TASK,
        "context": context_value,
        "execution_framework": framework,
        "title": title or task_id,
        "task_root": str(task_root),
        "created_at": _now(),
        "updated_at": _now(),
        "status": "CREATED",
        "knowledge_preflight_required": True,
        "required_dirs": list(REQUIRED_DIRS),
        "workspace_sync": {"status": "NA-NOT-RECORDED", "ok": None},
        "client_freshness": freshness,
        "session_state": session_state,
    }
    from . import runtime as _runtime
    record["runtime_env"] = _runtime.evidence()
    record["runtime_env_required"] = context_value == "platform_agent"
    _write_json(task_json, record)
    receipt_dir = task_dir / "receipts"
    _write_json(receipt_dir / "task-created.json", {"schema": RECEIPT_SCHEMA, **record})
    return {"ok": True, "task_dir": str(task_dir), "task": record}


def check_task(task_dir: str | Path, *, require_lstest: bool = True, require_knowledge: bool = False) -> dict[str, Any]:
    path = Path(task_dir).expanduser().resolve()
    problems: list[str] = []
    task: dict[str, Any] = {}
    if not path.is_dir():
        return {"ok": False, "task_dir": str(path), "problems": ["任务目录不存在"], "task": {}}
    task_json = path / "task.json"
    if not task_json.is_file():
        problems.append("缺少 task.json：先运行 ark-node task create")
    else:
        try:
            task = json.loads(task_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append("task.json 不是合法 JSON")
            task = {}
    if not isinstance(task, dict) or not task:
        task = {}
    if task:
        if task.get("schema") != TASK_SCHEMA:
            problems.append(f"task.json schema 必须是 {TASK_SCHEMA}")
        if str(task.get("task_id") or "") != path.name:
            problems.append(f"task.task_id={task.get('task_id')!r} 与目录名不一致")
        framework = str(task.get("execution_framework") or "").strip().lower()
        if require_lstest and framework not in FRAMEWORKS:
            problems.append("execution_framework 必须是 lstest")
        issue = str(task.get("issue_id") or "")
        local = str(task.get("local_task_id") or "")
        if not issue or (issue.startswith("NA-") and (not local or local.startswith("NA-"))):
            problems.append("task.json 缺少 issue_id/local_task_id")
        if not str(task.get("created_at") or "").strip():
            problems.append("task.json 缺少 created_at")
        workspace_sync = task.get("workspace_sync")
        if isinstance(workspace_sync, dict) and workspace_sync.get("ok") is False:
            problems.append("workspace_sync 未通过，先运行 ark-node workspace sync --apply")
        runtime_env = task.get("runtime_env")
        runtime_required = bool(task.get("runtime_env_required")) or str(task.get("context") or "") == "platform_agent"
        if not isinstance(runtime_env, dict) or not runtime_env:
            if runtime_required:
                problems.append(
                    "缺少 runtime_env：先运行 ark-node runtime evidence --task-dir <任务目录> --require")
        elif runtime_required:
            if runtime_env.get("ok") is False:
                blockers = runtime_env.get("blockers") or []
                detail = "; ".join(str(item.get("detail") or item.get("code") or "") for item in blockers[:3])
                problems.append(f"runtime_env 未通过（BLOCKED_RUNTIME_ENV）：{detail or runtime_env.get('code')}")
            interpreter = runtime_env.get("interpreter") if isinstance(runtime_env.get("interpreter"), dict) else {}
            if interpreter.get("matches_current") is False:
                problems.append(
                    "当前解释器不是 current.json 指向的运行时；用 ark-python 或平台统一环境执行")
        task_status = str(task.get("status") or "").strip().upper()
        knowledge_required = require_knowledge or task_status in ("RUNNING", "EXECUTING")
        if task.get("knowledge_preflight_required") and knowledge_required:
            snapshot = task.get("knowledge_snapshot")
            snapshot_status = ""
            if isinstance(snapshot, dict):
                snapshot_status = str(snapshot.get("status") or "").strip().upper()
            if snapshot_status not in ("PASS", "NO_KNOWLEDGE_HIT"):
                problems.append("缺少有效的 knowledge_snapshot：先运行 ark-node knowledge preflight")
    if not (path / "plan.md").is_file():
        problems.append("缺少 plan.md")
    for name in REQUIRED_DIRS:
        if not (path / name).is_dir():
            problems.append(f"缺少目录 {name}/")
    guard = _run_task_guard(path)
    if guard is not None and not guard.get("ok"):
        for item in guard.get("errors") or []:
            problems.append(
                f"lstest task_guard: {item.get('code')}: {item.get('message')}")
    return {"ok": not problems, "task_dir": str(path), "problems": problems, "task": task}


def _find_lstest_root(task_dir: Path) -> Path | None:
    candidates: list[Path] = []
    env_root = str(os.environ.get("LSTEST_ROOT") or "").strip()
    if env_root:
        candidates.append(Path(env_root))
    bases: list[Path] = [task_dir, *task_dir.parents, Path(__file__).resolve().parents[2], Path.cwd()]
    for base in bases:
        candidates.extend((base / "repos" / "lstest", base / "lstest"))
    seen: set[str] = set()
    for candidate in candidates:
        try:
            root = candidate.expanduser().resolve()
        except OSError:
            continue
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        if (root / "scripts" / "task_guard.py").is_file():
            return root
    return None


def _run_task_guard(task_dir: Path) -> dict[str, Any] | None:
    """Run lstest's start gate when the repository is available.

    ark-node remains usable as a standalone package: if lstest is not found,
    the registration gate still works and only the early script scan is skipped.
    """
    root = _find_lstest_root(task_dir)
    if root is None:
        return None
    script = root / "scripts" / "task_guard.py"
    try:
        process = subprocess.run(
            [sys.executable, str(script), "--task-dir", str(task_dir), "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"ok": False, "errors": [{
            "code": "TASK_GUARD_EXEC_FAILED", "message": str(error)}]}
    text = (process.stdout or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return {"ok": False, "errors": [{
            "code": "TASK_GUARD_BAD_OUTPUT", "message": (process.stderr or "")[-300:]}]}
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return {"ok": False, "errors": [{
            "code": "TASK_GUARD_BAD_OUTPUT", "message": (process.stderr or "")[-300:]}]}


def require_task(task_dir: str | Path, *, require_lstest: bool = True, require_knowledge: bool = False) -> dict[str, Any]:
    report = check_task(task_dir, require_lstest=require_lstest, require_knowledge=require_knowledge)
    if not report["ok"]:
        raise TaskGateError("BLOCKED_TASK_UNREGISTERED", "; ".join(report["problems"]), report)
    return report


def task_create_command(args: Any) -> int:
    from . import util
    try:
        result = create_task(
            args.task_id,
            root=getattr(args, "root", None),
            issue_id=getattr(args, "issue_id", "") or "",
            context=getattr(args, "context", "local_session") or "local_session",
            title=getattr(args, "title", "") or "",
            execution_framework=getattr(args, "execution_framework", "lstest") or "lstest",
            force=bool(getattr(args, "force", False)),
            index_uri=str(getattr(args, "index_uri", "") or "")
            if isinstance(getattr(args, "index_uri", ""), str)
            else "",
        )
    except TaskGateError as exc:
        util.emit(exc.as_dict())
        return util.EXIT_FAIL
    if getattr(args, "no_workspace_sync", False):
        sync = {
            "schema": "ark.workspace-sync.v1",
            "ok": None,
            "code": "NA-SKIPPED-BY-FLAG",
            "apply": False,
            "repos": {},
        }
    else:
        from . import workspace_sync
        names = [
            item.strip()
            for item in str(getattr(args, "repos", "") or "ark-node,lstest,burner,usb-tree").split(",")
            if item.strip()
        ]
        raw_root = str(getattr(args, "repos_root", "") or "").strip()
        repos_root = (
            Path(raw_root).expanduser().resolve()
            if raw_root else (util.workspace_root() / "repos").resolve()
        )
        sync = workspace_sync.sync_many(
            names,
            repos_root=repos_root,
            timeout=float(getattr(args, "workspace_sync_timeout", 180.0)),
            apply=True,
        )
        sync["status"] = "PASS" if sync.get("ok") else "BLOCKED"
        _write_json(Path(result["task_dir"]) / "receipts" / "workspace-sync.json", sync)
    task = result.get("task") or {}
    task["workspace_sync"] = sync
    task["updated_at"] = _now()
    if sync.get("ok") is False:
        task["status"] = "BLOCKED_WORKSPACE_SYNC"
    runtime_env = task.get("runtime_env") if isinstance(task.get("runtime_env"), dict) else {}
    runtime_required = bool(task.get("runtime_env_required"))
    if runtime_required and runtime_env.get("ok") is False:
        task["status"] = "BLOCKED_RUNTIME_ENV"
    _write_json(Path(result["task_dir"]) / "task.json", task)
    result["task"] = task
    result["workspace_sync"] = sync
    if sync.get("ok") is False:
        result.update({"ok": False, "code": sync.get("code") or "BLOCKED_WORKSPACE_SYNC"})
        util.emit(result)
        return util.EXIT_FAIL
    if runtime_required and runtime_env.get("ok") is False:
        blockers = runtime_env.get("blockers") or []
        detail = "; ".join(str(item.get("detail") or "") for item in blockers[:3])
        result.update({"ok": False, "code": "BLOCKED_RUNTIME_ENV", "detail": detail})
        util.emit(result)
        return util.EXIT_FAIL
    util.emit(result)
    return util.EXIT_OK


def task_check_command(args: Any) -> int:
    from . import util
    report = check_task(args.task_dir, require_lstest=not getattr(args, "no_lstest", False))
    util.emit(report)
    return util.EXIT_OK if report["ok"] else util.EXIT_FAIL
