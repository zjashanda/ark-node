"""命令行入口：子命令解析与分发。

约定
----
* 每个子命令把 ``argparse.Namespace`` 交给对应模块的 ``run()``，返回退出码。
* 模块按需导入：``ark-node identity`` 不需要网络与 fetch 依赖。
* ``fetch`` 子命令保留 ark-mesh 的历史参数形态（status/index/fetch/archive），
  其余 argv 原样透传，方便旧脚本平滑迁移。
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __version__, util


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ark-node",
        description="Ark 节点统一入口：环境同步 / 身份 / 任务目录 / 能力探测 / 安全取件",
    )
    parser.add_argument("--version", action="version", version=f"ark-node {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ---------------------------------------------------------------- env
    env = sub.add_parser("env", help="同步节点环境变量（真源：ark-env HTTP 分发）")
    env.add_argument("--base", default=None, help="分发服务基址，默认自动探测")
    env.add_argument("--user", default="ark", help="HTTP Basic 用户名（默认 ark）")
    env.add_argument("--pass-stdin", action="store_true", help="从 stdin 读取口令，避免命令行留痕")
    env.add_argument("--auth-file", default=None, help="口令文件，默认 ~/.config/ark/auth")
    env.add_argument(
        "--scope",
        default="user",
        choices=["user", "system", "machine"],
        help="写入作用域：user(~/.config/ark/env) / system(/etc/ark/env) / machine(Windows 机器级)",
    )
    env.add_argument("--diff", action="store_true", help="只打印将要变化的键名")
    env.add_argument("--apply", action="store_true", help="真正落盘（缺省为 dry-run）")
    env.add_argument("--offline", default=None, help="离线快照 JSON 路径，跳过网络")
    env.add_argument("--timeout", type=float, default=10.0, help="单次 HTTP 超时秒数")
    env.add_argument("--json", action="store_true", help="机器可读输出")

    # ----------------------------------------------------------- identity
    ident = sub.add_parser("identity", help="解析节点身份")
    ident.add_argument("--node-id", default=None, help="显式指定 node_id（最高优先级）")
    ident.add_argument("--hostname", default=None, help="显式指定 hostname；缺省读取本机主机名")
    ident.add_argument("--root", default=None, help="工作根目录，默认 $HOME")
    ident.add_argument("--json", action="store_true", help="机器可读输出")

    # --------------------------------------------------------------- init
    init = sub.add_parser("init", help="幂等初始化任务目录与运行时目录")
    init.add_argument("--task", default=None, help="任务 slug；缺省只初始化运行时目录")
    init.add_argument("--base-dir", default=None, help="任务根目录，默认 ~/.ark/tasks")
    init.add_argument("--dry-run", action="store_true", help="只输出将创建的目录")
    init.add_argument("--json", action="store_true", help="机器可读输出")

    # --------------------------------------------------------------- task
    task = sub.add_parser("task", help="任务登记与 H1/H2 门禁")
    task_sub = task.add_subparsers(dest="task_command", metavar="<action>")
    task_create = task_sub.add_parser("create", help="创建任务目录、task.json 和 plan.md")
    task_create.add_argument("--task-id", required=True)
    task_create.add_argument("--issue-id", default="")
    task_create.add_argument("--context", default="local_session", choices=["platform_agent", "local_session"])
    task_create.add_argument("--title", default="")
    task_create.add_argument("--execution-framework", default="lstest", choices=["lstest"])
    task_create.add_argument("--root", default=None, help="任务根目录；缺省 ARK_TASK_ROOT 或 ~/.ark/tasks")
    task_create.add_argument("--force", action="store_true", help="修复已存在任务的注册记录，不删除证据")
    task_create.add_argument("--repos-root", default=None, help="工作区 repos 根目录；缺省 <workspace>/repos")
    task_create.add_argument("--repos", default="ark-node,lstest,burner,usb-tree")
    task_create.add_argument("--workspace-sync-timeout", type=float, default=180.0)
    task_create.add_argument("--index-uri", default=None, help="index.json 路径或 URL；用于 runtime_lock 对账")
    task_create.add_argument(
        "--no-workspace-sync",
        action="store_true",
        help="跳过 OSS 工作区同步（仅离线诊断；正式任务不得使用）",
    )
    task_create.add_argument("--json", action="store_true")
    task_check = task_sub.add_parser("check", help="校验任务登记、plan.md 和 lstest 框架")
    task_check.add_argument("--task-dir", required=True)
    task_check.add_argument("--no-lstest", action="store_true", help="只校验任务登记，不要求 lstest（诊断用）")
    task_check.add_argument("--json", action="store_true")

    # -------------------------------------------------------------- probe
    probe = sub.add_parser("probe", help="探测节点能力，输出 ark-node-capability.v1")
    probe.add_argument("--json", action="store_true", help="机器可读输出（默认即 JSON）")
    probe.add_argument("--out", default=None, help="同时写入指定文件")
    probe.add_argument("--deep", action="store_true", help="额外探测 git remote / 磁盘明细")

    # ----------------------------------------------------------- netcheck
    net = sub.add_parser("netcheck", help="检查 8090/8091 的 TCP、健康、信任网段和端点候选")
    net.add_argument("--storage-api", default=None, help="8090 基址；缺省按 endpoints.json 候选")
    net.add_argument("--knowledge-api", default=None, help="8091 基址；缺省按 endpoints.json 候选")
    net.add_argument("--endpoints", default=None, help="endpoints.json 路径")
    net.add_argument("--lan-trust", default=None, help="lan-trust.json 路径")
    net.add_argument("--candidates", default=None, help="候选 JSON 文件或 storage=url1|url2,knowledge=url3")
    net.add_argument("--service", action="append", choices=["storage", "knowledge"], default=None,
                     help="只检查指定服务；可重复")
    net.add_argument("--timeout", type=float, default=3.0, help="单次 TCP/HTTP 超时秒数")
    net.add_argument("--allow-loopback", action="store_true", help="允许显式探测 loopback 候选（仅服务本机）")
    net.add_argument("--json", action="store_true", help="机器可读输出（默认）")

    # ------------------------------------------------------------ runtime
    run = sub.add_parser("runtime", help="管理统一 Python 运行时、venv、依赖锁和回滚")
    run_sub = run.add_subparsers(dest="runtime_command", metavar="<action>")
    run_check = run_sub.add_parser("check", help="只读校验当前运行时")
    run_check.add_argument("--lock", default=None, help="runtime.lock.json 路径或 URL")
    run_check.add_argument("--runtime-root", default=None, help="运行时根目录")
    run_check.add_argument("--requirements", default=None, help="依赖锁路径")
    run_check.add_argument("--skip-pip", action="store_true", help="只校验版本和文件，不执行 pip check")
    run_check.add_argument("--index", default=None, help="index.json 路径或 URL；校验 runtime_lock 对账")
    run_evidence = run_sub.add_parser("evidence", help="记录当前解释器与运行时证据（任务门禁用）")
    run_evidence.add_argument("--runtime-root", default=None, help="运行时根目录")
    run_evidence.add_argument("--no-imports", action="store_true", help="跳过关键依赖导入探针")
    run_evidence.add_argument("--task-dir", default=None, help="把证据写入该任务的 task.json")
    run_evidence.add_argument("--require", action="store_true", help="证据不通过时返回非零退出码")
    run_boot = run_sub.add_parser("bootstrap", help="下载/解压运行时并创建统一 venv")
    run_boot.add_argument("--lock", default=None, help="runtime.lock.json 路径或 URL")
    run_boot.add_argument("--runtime-root", default=None, help="运行时根目录")
    run_boot.add_argument("--requirements", default=None, help="依赖锁路径")
    run_boot.add_argument("--offline", action="store_true", help="只用本地缓存")
    run_boot.add_argument("--force", action="store_true", help="重建运行时和 venv")
    run_boot.add_argument("--skip-install", action="store_true", help="只创建 venv，不安装依赖（仅诊断）")
    run_boot.add_argument("--timeout", type=float, default=120.0, help="下载超时秒数")
    run_rollback = run_sub.add_parser("rollback", help="切换 current.json 到历史运行时")
    run_rollback.add_argument("--lock", default=None, help="runtime.lock.json 路径或 URL")
    run_rollback.add_argument("--runtime-root", default=None, help="运行时根目录")
    run_rollback.add_argument("--requirements", default=None, help="依赖锁路径")
    run_rollback.add_argument("--version", default=None, help="目标运行时版本")

    # ---------------------------------------------------------- knowledge
    knowledge = sub.add_parser("knowledge", help="知识上传唯一入口（8090 batch/seal）")
    knowledge_sub = knowledge.add_subparsers(dest="knowledge_command", metavar="<action>")
    upload = knowledge_sub.add_parser("upload", help="上传多文件知识包并回读 extraction job")
    upload.add_argument("--api", default=None, help="8090 存储 API")
    upload.add_argument("--knowledge-api", default=None, help="8091 知识 API")
    upload.add_argument("--node", default=None, help="节点名；缺省从 identity 解析")
    upload.add_argument("--hostname", default=None, help="主机名；缺省从 identity 解析")
    upload.add_argument("--token", default=None, help="存储 token；优先使用环境变量 ARK_STORAGE_TOKEN")
    upload.add_argument("--workspace", default=None, help="工作区；缺省使用 NAVS")
    upload.add_argument("--task", default=None, help="任务号；缺省使用 NAVS")
    upload.add_argument("--run", default=None, help="运行号；缺省使用 NAVS")
    upload.add_argument("--topic", default=None, help="知识主题 slug")
    upload.add_argument("--scope-type", default="RUN", choices=["RUN", "TASK"])
    upload.add_argument("--knowledge-token", default=None, help="8091 read token; prefer ARK_KNOWLEDGE_TOKEN or --knowledge-token-file")
    upload.add_argument("--knowledge-token-file", default=None, help="0600 file containing the 8091 read token; prefer ARK_KNOWLEDGE_TOKEN_FILE")
    upload.add_argument("--subject-key", default="")
    upload.add_argument("--group-id", default="", help="显式指定已存在的知识组；用于同组替换/续传")
    upload.add_argument("--agent-id", default="")
    upload.add_argument("--session-id", default="")
    upload.add_argument("--actor-type", default="", choices=["", "agent", "session"])
    upload.add_argument("--ip", default=None, help="声明 IP；缺省使用 identity 自动探测的主 IP")
    upload.add_argument("--source-kind", default=None, help="资料类型")
    upload.add_argument("--knowledge-form", default="generic", help="知识语义形态 slug；未知形态保留 generic")
    upload.add_argument("--sensitivity", default="internal", help="敏感性：public/internal/confidential/restricted")
    upload.add_argument("--language", default="zh-CN")
    upload.add_argument("--declared-verification", default="to-validate",
                        help="executed-verified/executed-single-run/reference-only/to-validate/evidence-gap/deprecated")
    upload.add_argument("--allow-sensitive", action="store_true", help="显式允许上传含凭据样式的文件；默认阻断")
    upload.add_argument("--task-dir", default="", help="lstest 任务目录；execution-evidence 必填")
    upload.add_argument("--run-dir", default="", help="lstest 结果目录；缺省取 task-dir/result 下最新运行")
    upload.add_argument("--lstest-root", default="", help="lstest 仓库根；缺省从 LSTEST_ROOT 或常见路径发现")
    upload.add_argument("--base-commit", default="")
    upload.add_argument("--base-version", default="")
    upload.add_argument("--file", action="append", default=[], dest="files", help="可重复指定文件")
    upload.add_argument("--recursive", action="store_true", help="单根目录递归收集：盘点 --root 下全部允许文件并记账（含未收集清单与覆盖率）")
    upload.add_argument("--include-subtree", action="append", default=[], dest="include_subtrees", help="仅收集指定顶层子树（可重复，配合 --recursive）")
    upload.add_argument("--exclude", action="append", default=[], dest="excludes", help="排除相对路径或子树（可重复，配合 --recursive）")
    upload.add_argument("--max-retries", type=int, default=2, help="网络重试上限（首次之外；429 读 Retry-After；401/403 不重试）")
    upload.add_argument("--checks", default="{}", help="适配校验结果 JSON")
    upload.add_argument("--log-sample", default="")
    upload.add_argument("--log-sample-note", default="")
    upload.add_argument("--source-ref", default="")
    upload.add_argument("--skill-name", default="")
    upload.add_argument("--root", default=".")
    upload.add_argument("--dry-run", action="store_true")
    upload.add_argument("--out", default=None)
    upload.add_argument("--timeout", type=float, default=20.0)
    upload.add_argument("--job-wait-seconds", type=float, default=30.0, help="wait for 8091 extraction job after upload")
    upload.add_argument("--job-poll-seconds", type=float, default=2.0, help="poll interval while waiting for extraction job")
    upload.add_argument("--skip-capability-check", action="store_true", help="仅隔离测试使用；正式智能体禁止")

    preflight = knowledge_sub.add_parser("preflight")
    preflight.add_argument("--task-dir", required=True)
    preflight.add_argument("--query", action="append", default=[], dest="queries")
    preflight.add_argument("--project", default="")
    preflight.add_argument("--device", default="")
    preflight.add_argument("--firmware", default="")
    preflight.add_argument("--chip", default="")
    preflight.add_argument("--capability", default="")
    preflight.add_argument("--skill", default="")
    preflight.add_argument("--type", default="")
    preflight.add_argument("--knowledge-api", default=None)
    preflight.add_argument("--knowledge-token", default=None)
    preflight.add_argument("--knowledge-token-file", default=None)
    preflight.add_argument("--timeout", type=float, default=15.0)
    preflight.add_argument("--allow-stale", action="store_true")
    preflight.add_argument("--dry-run", action="store_true")
    preflight.add_argument("--json", action="store_true")
    discover = knowledge_sub.add_parser("discover", help="只读扫描任务目录，生成待审核发现与复用统计")
    discover.add_argument("--task-dir", default=None, help="任务目录；只读扫描")
    discover.add_argument("--root", default=None, help="扫描根目录（与 --task-dir 二选一）")
    discover.add_argument("--task-id", default="", help="任务号；缺省用目录名")
    discover.add_argument("--knowledge-api", default=None, help="8091 基址；缺省 ARK_KNOWLEDGE_API")
    discover.add_argument("--no-reuse", action="store_true", help="跳过 8091 复用查询")
    discover.add_argument("--reuse-limit", type=int, default=20, help="最多查询多少个候选")
    discover.add_argument("--timeout", type=float, default=5.0)
    discover.add_argument("--out", default=None, help="发现报告输出路径")
    discover.add_argument("--json", action="store_true")
    bootstrap = sub.add_parser("bootstrap", help="初始化或更新本地锦衣卫 agent.md")
    bootstrap.add_argument("--index-uri", required=True, help="index.md 或 index.json 的本地/HTTP 地址")
    bootstrap.add_argument("--agent-dir", default=".noahsark/jinyiwei", help="本地锦衣卫目录")
    bootstrap.add_argument("--node", default=None, help="节点名；缺省从 identity 解析")
    bootstrap.add_argument("--platform", default=None, choices=["codex", "opencode"], help="本地会话平台")
    bootstrap.add_argument("--session-name", default=None, help="会话名称")
    bootstrap.add_argument("--session-id", default=None, help="稳定 session_id")
    bootstrap.add_argument("--session-created-at", default=None, help="会话创建时间")
    bootstrap.add_argument("--runtime", default=None, help="本地 runtime 标识")
    bootstrap.add_argument("--timeout", type=float, default=20.0, help="HTTP 超时秒数")
    bootstrap.add_argument("--dry-run", action="store_true", help="只校验并输出，不写本地文件")
    bootstrap.add_argument("--json", action="store_true", help="机器可读输出")

    # ------------------------------------------------------------ context
    ctx = sub.add_parser("context", help="判定平台智能体或本地会话上下文")
    ctx_sub = ctx.add_subparsers(dest="context_command", metavar="<action>")
    ctx_detect = ctx_sub.add_parser("detect", help="输出 ark.execution-context.v1")
    ctx_detect.add_argument("--context", choices=["platform", "local"], default=None)
    ctx_detect.add_argument("--validate-platform", action="store_true")
    ctx_detect.add_argument("--multica-bin", default="multica")
    ctx_detect.add_argument("--timeout", type=float, default=15.0)
    ctx_detect.add_argument("--out", default=None)
    ctx_detect.add_argument("--json", action="store_true")

    # ---------------------------------------------------------- agent-sync
    sync = sub.add_parser("agent-sync", help="同步平台 instructions 或本地 agent.md")
    sync.add_argument("--mode", required=True, choices=["platform", "local"])
    sync.add_argument(
        "--check",
        action="store_true",
        help="read-only compatibility alias; same as omitting --apply",
    )
    sync.add_argument("--apply", action="store_true", help="真正写入；缺省只读")
    sync.add_argument("--workspace-id", default=None)
    sync.add_argument("--agent-id", default=None)
    sync.add_argument("--run-id", default=None)
    sync.add_argument("--index-uri", default=None)
    sync.add_argument("--agent-dir", default=None)
    sync.add_argument(
        "--repos-root",
        default=None,
        help="optional repository root; platform mode checks repos only when provided, local mode defaults to repos",
    )
    sync.add_argument("--required-repos", default="ark-node,lstest,burner,usb-tree")
    sync.add_argument("--skip-repos", action="store_true")
    sync.add_argument("--receipt-dir", default=None)
    sync.add_argument("--backup-dir", default=None)
    sync.add_argument("--multica-bin", default="multica")
    sync.add_argument("--timeout", type=float, default=20.0)
    sync.add_argument("--retries", type=int, default=3)
    sync.add_argument("--allow-repair", action="store_true")
    sync.add_argument(
        "--adopt-existing",
        action="store_true",
        help="explicitly adopt non-empty instructions without ARK_RULES/TIER1 (default in compatibility mode)",
    )
    sync.add_argument(
        "--migrate-legacy-self-sync",
        action="store_true",
        help="explicitly remove deprecated ## 自更新 sections that reference agent-rules.json (default in compatibility mode)",
    )
    sync.add_argument(
        "--strict-template",
        action="store_true",
        help="restore fail-closed template handling; reject markerless instructions unless an explicit legacy flag is given",
    )
    sync.add_argument("--node", default=None)
    sync.add_argument("--runtime", default=None)
    sync.add_argument("--session-id", default=None)
    sync.add_argument("--local-platform", choices=["codex", "opencode"], default=None)
    sync.add_argument("--skip-receipt", action="store_true")
    sync.add_argument("--json", action="store_true")

    # --------------------------------------------------------------- agent
    agent = sub.add_parser("agent", help="智能体接入（幂等 ensure：平台 Agent 或本地会话）")
    agent_sub = agent.add_subparsers(dest="agent_command", metavar="<action>")
    ensure = agent_sub.add_parser(
        "ensure", help="幂等接入：已有更新、缺失预览/创建；默认 dry-run"
    )
    ensure.add_argument("--context", choices=["platform", "local"], default=None)
    ensure.add_argument("--workspace-id", default=None)
    ensure.add_argument("--agent-id", default=None)
    ensure.add_argument("--agent-name", default=None)
    ensure.add_argument("--role", default="jinyiwei")
    ensure.add_argument("--run-id", default=None)
    ensure.add_argument("--session-id", default=None)
    ensure.add_argument("--agent-dir", default=None)
    ensure.add_argument("--node", default=None)
    ensure.add_argument("--runtime", default=None)
    ensure.add_argument("--index-uri", default=None)
    ensure.add_argument("--storage-url", default=None)
    ensure.add_argument("--knowledge-url", default=None)
    ensure.add_argument("--repos-root", default=None)
    ensure.add_argument("--required-repos", default="ark-node,lstest,burner,usb-tree")
    ensure.add_argument("--skip-repos", action="store_true")
    ensure.add_argument(
        "--skip-workspace-sync",
        action="store_true",
        help="跳过接入时的 OSS 工作区同步（仅离线诊断；正式接入不得使用）",
    )
    ensure.add_argument("--workspace-sync-timeout", type=float, default=180.0)
    ensure.add_argument("--runtime-check-receipt", default=None, help="bootstrap 已生成的 ark-python --check JSON 回执")
    ensure.add_argument(
        "--apply",
        action="store_true",
        help="真正写入平台或本地；缺省只读（dry-run）",
    )
    ensure.add_argument(
        "--create",
        action="store_true",
        help="允许创建缺失的平台 Agent；必须与 --apply 同时使用才写平台",
    )
    ensure.add_argument("--receipt-dir", default=None)
    ensure.add_argument("--backup-dir", default=None)
    ensure.add_argument("--multica-bin", default="multica")
    ensure.add_argument("--timeout", type=float, default=20.0)
    ensure.add_argument("--retries", type=int, default=3)
    ensure.add_argument("--allow-repair", action="store_true")
    ensure.add_argument("--adopt-existing", action="store_true")
    ensure.add_argument("--migrate-legacy-self-sync", action="store_true")
    ensure.add_argument("--strict-template", action="store_true")
    ensure.add_argument("--local-platform", choices=["codex", "opencode"], default=None)
    ensure.add_argument("--skip-receipt", action="store_true")
    ensure.add_argument("--json", action="store_true")

    # -------------------------------------------------------------- fetch
    fetch = sub.add_parser("fetch", help="安全取件（status/index/fetch/archive）")
    fetch.add_argument("argv", nargs=argparse.REMAINDER, help="透传给 fetch 子命令")

    # ---------------------------------------------------------- workspace
    workspace = sub.add_parser("workspace", help="OSS 优先的工作区仓库同步")
    workspace_sub = workspace.add_subparsers(dest="workspace_command", metavar="<action>")
    ws_sync = workspace_sub.add_parser("sync", help="从 OSS 包恢复/更新工作区仓库")
    ws_sync.add_argument("--workspace-root", default=None, help="工作区根目录；缺省从 endpoints/当前目录推断")
    ws_sync.add_argument("--repos-root", default=None, help="仓库根目录；缺省 <workspace>/repos")
    ws_sync.add_argument("--repos", default="ark-node,lstest,burner,usb-tree")
    ws_sync.add_argument("--repo-base", default=None,
                         help="OSS repos 基址；缺省 noahsark/repos 公共地址")
    ws_sync.add_argument("--timeout", type=float, default=180.0)
    ws_sync.add_argument("--apply", action="store_true", help="真正下载与替换；缺省只检查")
    ws_sync.add_argument("--force", action="store_true", help="本地版本相同也重新校验并修复缺失文件")
    ws_sync.add_argument("--no-tools", dest="sync_tools", action="store_false", default=True,
                          help="只同步仓库，不检查/同步共享工具")
    ws_sync.add_argument("--tools-base", default=None, help="OSS tools 基址；缺省由 repos 基址推导")
    ws_sync.add_argument("--json", action="store_true")

    # ---------------------------------------------------------- asset
    asset = sub.add_parser("asset", help="工具资产：intake / fetch / promote")
    asset_sub = asset.add_subparsers(dest="asset_command", metavar="<action>")

    intake = asset_sub.add_parser("intake", help="上传到 8090 staging 并提交 8091 入库申请")
    intake.add_argument("--file", required=True)
    intake.add_argument("--id", default=None)
    intake.add_argument("--kind", default="tool",
                        choices=["tool", "firmware", "package", "dataset", "script"])
    intake.add_argument("--version", default=None)
    intake.add_argument("--tier", default="knowledge", choices=["knowledge", "burner"])
    intake.add_argument("--usage", required=True)
    intake.add_argument("--platform", default="")
    intake.add_argument("--target-chip", default="")
    intake.add_argument("--interpreter", default="")
    intake.add_argument("--entrypoint", default="")
    intake.add_argument("--dependency", action="append")
    intake.add_argument("--source", default="")
    intake.add_argument("--issue", default="")
    intake.add_argument("--agent", default="")
    intake.add_argument("--node", default=None)
    intake.add_argument("--scope", default="")
    intake.add_argument("--approved-by", default="")
    intake.add_argument("--approved-at", default="")
    intake.add_argument("--storage-api", default=None)
    intake.add_argument("--knowledge-api", default=None)
    intake.add_argument("--token", default=None)
    intake.add_argument("--knowledge-token", default=None)
    intake.add_argument("--timeout", type=float, default=60.0)
    intake.add_argument("--json", action="store_true")

    asset_fetch = asset_sub.add_parser("fetch", help="按 asset_id 取回已上架工具并校验 sha256")
    asset_fetch.add_argument("--id", required=True)
    asset_fetch.add_argument("--dest", default=".")
    asset_fetch.add_argument("--node", default=None)
    asset_fetch.add_argument("--knowledge-api", default=None)
    asset_fetch.add_argument("--knowledge-token", default=None)
    asset_fetch.add_argument("--timeout", type=float, default=60.0)
    asset_fetch.add_argument("--json", action="store_true")

    promote = asset_sub.add_parser("promote", help="发布侧：从 8090 取对象、写 OSS 并置 published")
    promote.add_argument("--id", required=True)
    promote.add_argument("--note", default="")
    promote.add_argument("--node", default=None)
    promote.add_argument("--storage-api", default=None)
    promote.add_argument("--knowledge-api", default=None)
    promote.add_argument("--token", default=None)
    promote.add_argument("--knowledge-token", default=None)
    promote.add_argument("--timeout", type=float, default=60.0)
    promote.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.command:
        build_parser().print_help(sys.stderr)
        return util.EXIT_USAGE
    if args.command == "agent-sync" and getattr(args, "check", False):
        if args.apply:
            util.info("--check and --apply are mutually exclusive")
            return util.EXIT_USAGE
        args.apply = False

    try:
        if args.command == "env":
            from . import envsync

            return envsync.run(args)
        if args.command == "identity":
            from . import identity

            return identity.run(args)
        if args.command == "init":
            from . import initspace

            return initspace.run(args)
        if args.command == "task":
            from . import task_gate

            if getattr(args, "task_command", None) == "create":
                return task_gate.task_create_command(args)
            if getattr(args, "task_command", None) == "check":
                return task_gate.task_check_command(args)
            util.info("task requires a subcommand: create|check")
            return util.EXIT_USAGE
        if args.command == "probe":
            from . import probe

            return probe.run(args)
        if args.command == "netcheck":
            from . import netcheck

            return netcheck.run(args)
        if args.command == "runtime":
            from . import runtime

            return runtime.run(args)
        if args.command == "knowledge":
            from . import knowledge

            return knowledge.run(args)
        if args.command == "bootstrap":
            from . import bootstrap

            return bootstrap.run(args)
        if args.command == "context":
            from . import context

            return context.run(args)
        if args.command == "agent-sync":
            from . import agent_sync

            return agent_sync.run(args)
        if args.command == "agent":
            if getattr(args, "agent_command", None) != "ensure":
                util.info("agent requires a subcommand: ensure")
                return util.EXIT_USAGE
            from . import agent_ensure

            return agent_ensure.run(args)
        if args.command == "fetch":
            from . import fetch as fetch_mod

            return fetch_mod.main(args.argv)
        if args.command == "asset":
            from . import assets
            return assets.run(args)
        if args.command == "workspace":
            if getattr(args, "workspace_command", None) != "sync":
                util.info("workspace requires a subcommand: sync")
                return util.EXIT_USAGE
            from . import workspace_sync

            return workspace_sync.run(args)
    except SystemExit as exc:  # 子模块用 SystemExit 表达退出码
        code = exc.code
        return code if isinstance(code, int) else util.EXIT_FAIL
    except KeyboardInterrupt:
        util.info("interrupted")
        return 130

    return util.EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
