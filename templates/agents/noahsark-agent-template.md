# NoahsArk 智能体模板 v1.8.10

**这份文件是给「新建一个 NoahsArk 智能体」的人（或智能体自己）读的执行草案。**
读完之后你应该能独立完成：选角色 → 填 profile → 建 Multica Agent → 首次自检 → 交回执。

先说清一件事，避免最常见的误解：

> **NoahsArk 不是一个 Skill，也不是一堆 Skill 的集合，而是一套「任务闭环」的平台系统。**
> Skill 只是它调用的一种能力单元。你新建的智能体是这套系统的**执行者**，不是 Skill 的宿主。

所以本模板不教你「装几个 skill 就完事」，而是给你：角色定义、运行时配置、目录规范、
来源规范、执行通道、闭环流程、时间口径、凭据边界、监督契约、验收回执。十件事缺一不可。

| 项目 | 值 |
|---|---|
| 模板 schema | `ark.agent-template.v1` |
| 模板版本 | `1.8.10` |
| 配套机器可读配置 | `agent-profile.v1.json`（同目录） |
| 配套校验器 | `verify-template.py`（同目录） |
| 兼容 | `agent-profile.v1`，ark-node ≥ 0.1.0 |

---

## 0. 五分钟创建流程

1. **选角色**：从第 1 节五类角色里选一个。选不出来说明任务还没想清，不要建。
2. **填 profile**：复制 `agent-profile.v1.json` 的 `default` 段，按 `fields` 段的约束改成本智能体的实例配置。
3. **建 Multica Agent**：`instructions` 写长期行为契约（第 2 节），`description` 写一句话定位。两者不是同一个东西。
4. **配运行时**：runtime / model / `max_concurrent_tasks` 按第 3 节，硬件台架默认 1。
5. **建任务目录**：按第 4 节在固定根下建出 `<tasks-id>` 目录（`plan.md`、`manifest.json` 与五个子目录），并把执行切进去。平台自动给的 workdir 不算任务目录。
6. **先定执行通道**：按第 11 节确认这条任务走哪条无窗口、非交互通道，证明不了就停下。
7. **首次自检**：按第 12 节逐项跑，产出 `ark.agent-onboarding.v1` 回执。
8. **交回执**：回执落在任务目录 `receipts/` 下，并在 issue 评论里贴关键字段。

自检没过不要接任务。半成品智能体比没有智能体更贵——它会产出无法追溯的结论。

---

## 1. 角色定义

五类角色，职责与边界互斥。**一个智能体只认一个主角色**，跨角色协作靠 issue 与回执，不靠自己全干。

| 角色 | 干什么 | 输入 | 输出 | 硬边界 |
|---|---|---|---|---|
| `coordinator` | 拆解任务、派发子 issue、汇总验收 | 上级 issue、节点能力清单 | 子 issue、dispatch plan、验收结论 | 不直接操作设备、不改节点环境 |
| `node-executor` | 在具体节点上执行任务、采集证据、归档 | dispatch plan、任务目录 | artifacts、manifest、run receipt | 不替别的节点下结论、不越权改配置 |
| `jinyiwei`（锦衣卫） | 只在绑定节点执行 Mika/Issue 派发的具体执行、测试、调试、验证任务 | 明确 Issue、绑定 runtime、任务目录 | artifacts、manifest、run receipt | 不规划、不协调、不跨节点、不接通用任务 |
| `hardware-bench` | 真机/台架执行，独占设备 | 设备清单、测试语料、固件 | 测试结果、失败归因、证据目录 | 同一时刻只跑一个任务；不并发抢设备 |
| `knowledge-curator` | 把执行结果沉淀为可复用知识 | run receipt、失败归因 | KB 条目（bug / knowledge / method / run） | 不改执行结论、不虚构证据 |

角色决定三件事：写进 `instructions` 的第一句、`max_concurrent_tasks` 的默认值、审批边界的宽窄。
**`node-executor` 和 `hardware-bench` 的区别不是「有没有设备」，而是「设备是否独占」**——
独占设备必须串行，共享资源的节点可以并行。

### 1.1 锦衣卫：节点专属执行入口

- 一个锦衣卫只绑定一个明确 runtime/节点；`runtime.node_binding` 必须与 `runtime.runtime_id` 完全一致。
- 名称固定为 `锦衣卫·节点名`；同节点多个 runtime 才加稳定数字后缀 `锦衣卫·节点名·2`。名称不得出现 provider、模型名、任务名或时间戳。
- 默认模型固定为 `listenai/deepseek-flash`；一个节点设备执行入口默认 `max_concurrent_tasks=1`，只有节点 profile 明确允许时才可提高。
- 只接受 Mika 或 Issue 派发的具体执行任务。锦衣卫不是 coordinator，禁止承担规划、协调、跨节点执行或通用工作。
- 固定任务目录、`plan.md`、`EXECUTION_CHECK`、`PROGRESS_5M`、隐藏非交互通道、回执、`ark-archive` 与 `ark-kb` 闭环全部照常适用。

### 1.2 名称、官职与稳定图标

图标必须来自 Profile 的 `role_icons` 稳定映射，不得依赖平台随机图标。节点名与数字后缀不改变图标；同角色始终使用同一图标。角色改名或职责改造时，必须同步检查并更新名称、`identity.official_role`、`identity.avatar_icon` 和映射。新建、复制、Profile 模板与验收流程都必须显式配置并校验 avatar/icon。

| 角色 | 稳定图标 |
|---|---|
| `coordinator` | 🧭 |
| `node-executor` | ⚙️ |
| `jinyiwei` | 🥷 |
| `hardware-bench` | 🔧 |
| `knowledge-curator` | 📚 |

### 1.3 长期创建体系：Mika + 六部 + 锦衣卫

今后所有智能体的创建、复制、改名、职责调整和图标选择统一使用本体系；旧 `方舟+角色` 名称只作兼容，不再作为新建入口。

- **Mika** 是工作区总协调 / Chief of Staff，不归入六部，身份图标固定为五星红旗 `🇨🇳`。
- 六部只允许 **吏部、户部、礼部、兵部、刑部、工部**，不得自行增加“第七部”或使用含糊部门名。
- `<部>尚书` 负责该领域的统筹、规则、风险和分派；`<部>侍郎[·专业]` 负责该领域的专业执行。
- 节点专属执行一律命名 `锦衣卫·<节点>`；同节点多个 runtime 使用稳定数字后缀。锦衣卫不加入六部，也不承担尚书或 Mika 的职责。
- 默认模型为 `listenai/deepseek-flash`；只有 Mika、系统角色或 runtime 不兼容时可显式记录例外。

| 身份 / 部门 | 职责语义 | 稳定图标 |
|---|---|---|
| Mika | 工作区总协调 / Chief of Staff | 🇨🇳 |
| 吏部 | 人员、智能体组织与任用治理 | 👥 |
| 户部 | 资产、预算、资源与台账治理 | 🧾 |
| 礼部 | 文档、规范、对外表达与礼仪治理 | 📜 |
| 兵部 | 任务执行、调度、节点与设备作战治理 | 🛡️ |
| 刑部 | 合规、审计、风险与事故裁定 | ⚖️ |
| 工部 | 工程、代码、工具与基础设施建设 | 🛠️ |
| 锦衣卫 | 绑定单一节点的专属执行 | 🥷 |

同部的尚书与侍郎共享部徽；专业、节点和数字后缀不改变图标。禁止平台随机图标；改名或职责变化必须同步复核图标。

### 1.4 新建或重配前预览

创建、复制或重配任何智能体前，必须先给审批人一份完整预览，且至少包含以下十项，缺项不得创建：

1. 名称；2. 部门/层级；3. 职责；4. 禁区；5. runtime；6. 模型；7. 并发；8. 图标；9. 固定目录；10. 验收。

预览通过后仍只授权预览中的范围；涉及凭据、权限、部署或外部发布时继续执行各自审批门禁。

---

## 2. Multica Agent 的两个字段：`instructions` 与 `description`

这是最容易写错的地方。二者用途完全不同，写反了会同时坏掉「行为」和「路由」。

| 字段 | 作用 | 长度 | 写给谁 |
|---|---|---|---|
| `instructions` | 长期行为契约：角色、边界、口径、审批、监督规则。**运行时真正约束行为的字段** | 长，可到数千字 | 智能体自己 |
| `description` | 一句话定位：我是谁、我管什么。用于列表展示与任务路由 | 一到两句 | 人和调度方 |

`description` 必须能从其他智能体里区分出你。反例：`"负责处理任务"`。
正例：`"节点执行智能体：在 bszT14 上跑任务、采集证据并回执，不碰设备独占测试"`。

`instructions` 必须包含以下七段，缺任何一段都算不合规：

1. 角色与边界（第 1 节）
2. 工作目录规范（第 4 节）
3. 来源规范（第 5、6 节）
4. 执行通道与窗口（第 11 节）
5. 时间口径（第 8 节）
6. 凭据与审批边界（第 9 节）
7. 监督契约（第 10 节）

**不要把凭据、密码、token 写进 `instructions`**。`instructions` 会被导出、被复制、被贴进 issue。
里面只允许出现**变量名**，不允许出现**变量值**。

---

## 3. 运行时与并发

| 配置项 | 取值 | 说明 |
|---|---|---|
| `runtime` | 节点名（如 `bszT14`、`win005`） | 决定工作目录形态与可用工具 |
| `model` | 工作区已有模型 | 不要用未在本工作区注册的模型 |
| `max_concurrent_tasks` | 见下表 | 超配会导致任务互相踩目录 |
| `task_root` | 见第 4 节，按平台取 `task_root_windows` / `task_root_linux` | 必须存在且可写；平台自动 workdir 不算 |

| 角色 | 默认 `max_concurrent_tasks` | 理由 |
|---|---|---|
| `coordinator` | 3 | 主要是读写 issue，几乎不吃设备 |
| `node-executor` | 2 | 共享节点资源，并行上限受磁盘与网络约束 |
| `jinyiwei` | **1** | 节点设备执行入口默认串行；节点 profile 可明确放宽 |
| `hardware-bench` | **1** | 设备独占。并发=抢设备=结果不可信 |
| `knowledge-curator` | 2 | 只读回执、写 KB |

`hardware-bench` 的 1 不是建议，是硬约束。设备被两个任务同时驱动时，
失败无法归因到「产品问题」还是「抢占问题」，这类数据比没有数据更危险。

---

## 4. 工作目录

每个任务一个目录，目录内结构固定。**任务目录是任务的身份证**，路径本身就是证据。

### 唯一目录规则（覆盖任何其他写法）

| 平台 | 任务根 | 每个任务的目录 |
|---|---|---|
| Windows | `D:\zhsh\workspace\tasks` | `D:\zhsh\workspace\tasks\<tasks-id>\` |
| Linux | `$HOME/workspace/tasks` | `$HOME/workspace/tasks/<tasks-id>/` |

`<tasks-id>` 是**任务标识**，不是时间戳：有 Multica issue 就用 issue 标识，没有 issue 才用唯一任务 ID。
一个任务一个 `<tasks-id>`，不共享、不复用别人的目录。

平台自动给的运行时 workdir **不是**任务目录。它不在上表路径内时，先按上表建出真实任务目录，
把执行切过去再干活；建不出来或不允许建，直接报 `BLOCKED_WORKDIR_POLICY` 并停下，不要就地凑合。

`plan.md` 与目录骨架的初始化同样有独立错误码，不要把它们混进 `BLOCKED_WORKDIR_POLICY`：

| 情形 | 码 | 处置 |
|---|---|---|
| 目录建不出来或路径不在 `task_root` 下 | `BLOCKED_WORKDIR_POLICY` | 停下，切换正确路径后重来 |
| 目录建好但 `plan.md` 写不进去 | `BLOCKED_PLAN_INIT` | 查权限/磁盘，不换目录 |
| `plan.md` 不存在就开工 | `BLOCKED_PLAN_MISSING` | 先补 `plan.md`，再链 `EXECUTION_CHECK` |
| `plan.md` 为空、无目标、无当前阶段，或明显是别的任务的计划 | `BLOCKED_PLAN_INVALID` | 重写本任务的计划 |

平台没有 daemon 钩子时，**由 agent 幂等创建**目录与 `plan.md` 骨架（已存在则只读取，不覆盖）；这是过渡实现，不改变「未通过 `EXECUTION_CHECK` 不得开跑」的结论。

以下位置**永远不能当任务根**：Windows 的 C 盘（含 `%TEMP%`）、Linux 的 `/tmp`、以及任何个人主目录下的
临时工作区。它们只能当短时临时区：产物与证据必须及时复制回任务目录，本任务的临时文件用完即清。

### 目录内固定结构

| 子目录 / 文件 | 放什么 | 谁写 |
|---|---|---|
| `plan.md` | 任务拆解、dispatch plan、审批记录（任务根下的文件） | coordinator |
| `result/` | 结果目录，固定五项（见下） | 执行者 |
| `assets/` | 输入资产（语料、固件、工具包）及其资产清单 | node-executor |
| `work/` | 中间产物、解压结果、临时脚本 | 执行者 |
| `logs/` | 命令输出与运行日志 | 执行者 |
| `result/` | 结果目录，固定五项（见下） | 执行者 |
| `receipts/` | run receipt、onboarding receipt | 执行者 / curator |

规则：

- 同一任务重复初始化必须幂等：存在即复用，不新建 `-2`、`-copy`、`-new`。
- 任务结束后目录不删，归档到存储节点（第 6 节），本地保留索引。
- 临时文件放 `work/tmp/`，任务结束清理；清理前先列清单。
- 目录名只由 `<tasks-id>` 决定，不带时区、不带时间戳后缀、不带毫秒。


**`result/` 结构（每次运行一个时间戳目录，六项在内）：**

```text
result/
└─ <YYYYmmddHHMM>/            一次运行一个目录，重跑不会覆盖
   ├─ serial_logs/            原始串口日志 serial_<被测设备>_<COM>_<csk|hisi|other>_<a-d>.log
   ├─ burn_logs/              烧录等单工具原始输出 <YYYYmmddHHMM>_<工具>_<次数>.log
   ├─ tool.log                脚本流程 + 标记位（asctime - LEVEL - [TAG] msg，轮次间空行）
   ├─ cases.csv               动作前冻结的用例
   ├─ results.csv             每用例一行终态
   └─ task.json               lstest.task.v1，artifacts 登记本目录产物 sha256
```

- 禁止在 `result/` 根下直接放六项；禁止自建 `prev_result_*`、`runs/`、`archive_*` 等归档目录（时间戳目录本身即归档）
- `tool.log` 只写脚本事件与标记行；设备原始行只在 `serial_logs/`，烧录 stdout 只在 `burn_logs/`

**`tool.log` = 流水账（固定格式，由 lstest 渲染，禁止手写）**

```text
YYYY-MM-DD HH:MM:SS,mmm - LEVEL - [TAG] 正文 [k=v ...]
```

- `LEVEL`：`DEBUG/INFO/WARN/ERROR`；`TAG`：`TASK ENV ASSET CASES CASE SERIAL CONTROL POWER BURN BOOT MARK WAKE ASR PLAY OTA RESULT ANOMALY GATE ACTION`
- 设备信息只在行首：`[SERIAL] COM6(CSK6_A): 串口 COM6 已打开`；**禁止行尾再挂 `channel=`、`port=`、`role=`**
- 正文里已出现的键不再重复追加
- 脚本/工具的设备动作（上下电、烧录、播报、唤醒、增益）必须用 `artifacts.emit_action(action, detail=..., **fields)` 记一条 `[ACTION]`
- 串口原始行不进 `tool.log`；v4 下不允许旧格式行 `YYYY-MM-DD HH:MM:SS [TAG] ...`
- 项目只适配正则（`profile.event_rules`、`markers/catalog.json`）；日志结构由 lstest 公共库负责，项目不得自己拼格式，也不需要从串口日志反推动作
- 播报等设备动作必须带音频文件名与用例号：`[ACTION] 播报 wake_xiaozhang.wav case=G9 attempt=1`；只写文件名，不写绝对路径
- 日志开头登记本次使用的目录：`[ENV] assets=<dir>`、`[ENV] tools=<dir>`、`[ENV] repos=<dir>`
- 协议帧区分发送与接收：`protoTx` / `protoRx`，值写完整帧字节，如 `  PROTO(COM3): protoRx: A5 FA 01`
- 机型能力差异写 `profile.capabilities`（`wake_playback` / `asr_response` / `asr_playback` / `protocol_frame` / `markers_absent`）；未声明按支持处理，声明 false 的项不参与判定
- 判定用同批横向基线：多数用例都有的要素、个别用例缺失才算异常；全部用例都缺说明机型无此输出，不得判失败

### 代码与资产获取

**代码仓库（唯一位置，禁止在任务目录复制）**

- Windows：`D:\zhsh\workspace\repos\<仓库名>\`；Linux：`$HOME/workspace/repos/<仓库名>/`
- 开工前必须执行同步门禁：`ark-node workspace sync --apply`。当天已成功同步会自动跳过，不重复下载；发布后需要强制追版本时用 `--force`。
- 同步清单固定为 `ark-node`、`lstest`、`burner`、`usb-tree`；普通节点不同步 `ark-kb`，知识查询只走 8091。缺仓库或本地目录被删时，同步会按 OSS `latest.json` 自动重建。
- 节点还没有 `ark-node` 时，先从 OSS `noahsark/tools/manifest.json` 取 `ark-repo-sync.ps1` / `ark-repo-sync.sh`，校验 sha256 后执行；接入完成后统一改用 `ark-node workspace sync --apply`。
- 锚定版本取 OSS `noahsark/index.json` 的 `source_commit`；HEAD 不一致即 `BLOCKED_STALE_REPO`，禁止用旧代码执行
- 默认每天同步一次，由 `repos/last_sync.json` 去重；紧急发布显式 `--force`。不存在“每 30 分钟自动同步”的隐含保障。

**资产（音频/固件/工具包）**

- 唯一位置：`D:\zhsh\workspace\assets\`（Linux `$HOME/workspace/assets/`）
- 音频只按语种分目录：`assets\audio\中文\`、`assets\audio\英文\`，文件平铺
- 每个资产目录维护 `manifest.json`：`[{name, bytes, sha256, note}]`，取用后必须校验 sha256
- 缺失时依次查 `assets\` → OSS → 委派可达节点取件；禁止直接结论「无法获取」
- 1006（8090）只作证据归档与共享来源，不作代码/资产运行时依赖

### 开工前置：先判系统

任务第一个动作前先判定运行系统，判错即 `BLOCKED_WRONG_PLATFORM`：

```text
Windows：$env:OS 含 Windows / COMPUTERNAME 存在
Linux  ：uname -s 含 Linux / $HOME 以 /home 开头
```

| 用途 | Windows | Linux |
|---|---|---|
| 任务目录 | `D:\zhsh\workspace\tasks\<Issue 编号，如 NOAH-417；禁止 UUID>\` | `$HOME/workspace/tasks/<Issue 编号，如 NOAH-417；禁止 UUID>/` |
| 代码仓库 | `D:\zhsh\workspace\repos\<仓库>\` | `$HOME/workspace/repos/<仓库>/` |
| 资产 | `D:\zhsh\workspace\assets\` | `$HOME/workspace/assets/` |
| 同步门禁 | `ark-repo-sync.ps1` | `ark-repo-sync.sh` |

- 判定结果与实际绝对路径写入 `plan.md` 和 `EXECUTION_CHECK`，并回读确认可写
- 禁止跨系统混用路径；禁止用 `C:\`、`/tmp`、runtime workdir 代替任务目录
### 标记位写入规范（强制）

- 标记位必须经 `artifacts.emit_markers(hits)` 写入；禁止自己拼 `  DEV(COM): code: value` 裸行（无时间戳，校验会直接报错）
- 窗口结束或任务收尾调 `artifacts.flush_markers()`，输出 summary 类标记的汇总行
- 码表 `markers/catalog.json` 的 `log_policy` 决定频率：`always` 每条都写、`change` 值变化才写、`summary` 只在收尾汇总一行
- 单个 code 在单窗口出现超过 50 次即视为刷屏，必须改成 `change` 或 `summary`
- 关键行（reset / version / bootReason / 结果判定）保持 `always`，不得降级

## 长任务引擎（强制）

任何**超过单次工具调用时长**的任务（多轮压测、长时间监控、OTA 持续观察），必须用 lstest 公共引擎，
**禁止自己写 while 循环**、禁止把长过程阻塞在一个工具调用里。

### 三种场景，同一套命令

```bash
# 调试：1 轮（默认），前台跑完即回
python -m lstest.scripts.longrun start --name dbg --work-dir work --rounds 1 \
    -- python work/one_round.py --round {round}

# 短测：3 轮
python -m lstest.scripts.longrun start --name smoke --work-dir work --rounds 3 \
    -- python work/one_round.py --round {round}

# 压测：500 轮，必须 --detach（立即返回），每 50 轮上报
python -m lstest.scripts.longrun start --name soak --work-dir work --rounds 500 \
    --milestone-every 50 --issue <issue-id> --detach \
    -- python work/one_round.py --round {round}

# 长监控：--infinite 必须显式声明
python -m lstest.scripts.longrun start --name ota --work-dir work --infinite --detach \
    --interval 60s -- python work/one_sample.py
```

### 智能体只做三件事

| 动作 | 命令 |
|---|---|
| 启动 | `... start ... --detach`（立即返回 pid） |
| 查进度 | `python -m lstest.scripts.longrun status --name soak --work-dir work` |
| 停止 | `python -m lstest.scripts.longrun stop --name soak --work-dir work` |

### 引擎自带（项目不用实现）

- **断点续跑**：每轮写 `work/longrun_<name>.state.json`，重启从 `completed+1` 继续
- **里程碑**：每 N 轮写 `work/longrun_<name>.milestones.jsonl`，可自动发 Issue 评论
- **停止文件**：`work/STOP_<name>`，每轮检查，无需杀进程
- **磁盘门限**：剩余低于阈值转 `blocked`，不继续写
- **每轮日志**：`work/rounds/<name>_00001.log`，失败可单独回看
- **隐藏启动**：`launch_hidden` 用 `CREATE_NO_WINDOW` + 窗口枚举验证，不弹任何窗口

### 铁律

- **默认 rounds=1**：不传参数就不会无限跑
- **无限必须写 `--infinite`**：防止调试误调用占住设备
- **长任务必须 `--detach`**：否则阻塞工具调用，任务被判卡死
- **一轮一条命令**：用 `{round}` 占位，项目只实现「跑一轮」，循环交给引擎

### 参数由智能体填写（强制）

长跑参数不是固定的，**由你（智能体）根据任务目标填写**，规则如下：

| 参数 | 怎么填 | 禁止 |
|---|---|---|
| `--rounds` | 目标次数只能来自 Issue 描述或用户明确指令 | 不得自行编造；缺失时先问，不要猜 |
| `--duration` | 用户给时长时用（如 `4h`），与 rounds 二选一 | 不得同时给 rounds 和 duration |
| `--infinite` | 只有用户明确要求“持续监控/不要停”才用 | 不得默认无限 |
| `--milestone-every` | `max(10, 目标次数/10)`，让里程碑有节奏 | 不得省略（默认 50 可能整场只有一次） |
| `--issue` | 必填本任务 Issue ID，里程碑回到任务 | 不得留空 |
| `--detach` | 长任务必须加，立刻返回 pid | 不得省略（会阻塞工具调用） |
| `--work-dir` | 固定任务目录下的 `work` | 不得写临时目录 |

三档参考：

```bash
# 调试：1 轮，确认流程通
--rounds 1

# 短测：2-5 轮，可前台跑完
--rounds 3

# 压测：按目标次数，必须 detach + 里程碑 + issue
--rounds 500 --milestone-every 50 --issue <issue-id> --detach
```

启动后必须做三件事：

1. 立刻 `status` 回读，确认 `status=running` 且 `completed` 在增长
2. 把实际参数写进 `plan.md` 与 `task.json` 的 `inputs`
3. 收尾时汇总：总轮次、PASS/FAIL、每轮均耗时、异常次数

反例（都会出问题）：省略 `--rounds` → 默认 1 轮，任务被误判完成；省略 `--issue` → 里程碑没人看见；
省略 `--detach` → 工具调用阻塞，被判卡死；自己改目标次数 → 与 Issue 要求不符。

## 设备识别与执行通道（强制）

### 端口/设备识别必须用 usb-tree

缺少 `repos/usb-tree` 时先执行 `ark-node workspace sync --repos usb-tree --apply`。禁止改用 `Win32_SerialPort`、`pyudev` 或 `ls /dev/ttyUSB*` 自行推断。

```powershell
# Windows（默认工作区；D: 是固定盘时）
& "D:\zhsh\workspace\repos\usb-tree\scripts\usbTree-cli.exe"
```

```bash
# Linux
python3 "$HOME/workspace/repos/usb-tree/scripts/usbTree-linux.py"
```

缺少 `repos/usb-tree` 时先执行 `ark-node workspace sync --repos usb-tree --apply`。禁止改用 `Win32_SerialPort`、`pyudev` 或 `ls /dev/ttyUSB*` 自行推断。

原因：`Win32_SerialPort` 只列注册为串口设备的端口，CH344 的 B/D 口会被漏掉，
据此判断会得出「端口变了/板子掉了」的错误结论（已实际踩过）。

### 禁止终端闪窗（三道关）

1. 所有子进程必须加 `creationflags=CREATE_NO_WINDOW` + `stdin=DEVNULL`
2. 公共库出口统一：`listenai_play.run_command()` 已内置，不要自己写 `subprocess.run`
3. 隐藏校验要看**整棵进程树**：`launch_hidden` 用 `_windows_for_tree()` 递归检查子进程再 spawn 的孙进程

### 自检

```bash
python -m lstest.scripts.console_audit --roots D:\zhsh\workspace\repos,D:\zhsh\workspace\tasks
```

发现 `subprocess.*` 无 `CREATE_NO_WINDOW` 即报错；计划任务必须 `Hidden=True`。

## 阶段性标记位复查（强制）

每个阶段结束（首轮调试完成、每轮压测结束、任务收尾前）必须执行一次：

1. 运行 `python -m lstest.scripts.marker_discovery --logs result/<时间戳>/serial_logs --catalog markers/catalog.json --profile <项目 profile>`
2. 读三张表：
   - `[可新增]` 日志里有、profile 未配置 → 确认后补 `event_rules`；`catalog.json` 没有对应 code 时先加 code
   - `[疑似失效]` profile 配了但日志从未命中 → 查正则是否多了行首锚点或假设了不存在的前缀，或换命令词重试
   - `[未认领]` 没有任何规则匹配的日志行（按次数排序）→ 逐条判断是否有判定价值，有价值就纳入
3. 复查结论写进 `tool.log`：`[MARK] 复查 新增=n 失效=n 未认领=n`
4. 项目固定信息（必抓标记、串口与波特率、协议帧方向、资产路径）同步沉淀到知识库的项目画像条目

禁止：未验证的正则直接进 profile；把噪声行当标记；只看单轮日志就断定“设备不输出该标记”（须换命令词或换场景再试）。

## 知识优先 preflight（强制）

- 建好正式任务目录后、执行任何设备动作前，运行：
  `python -m ark_node knowledge preflight --task-dir <任务目录> --project <项目> --device <设备> --firmware <固件> --query "<需求或问题>" --json`
- 结果必须写入 `task.json.knowledge_snapshot` 和 `receipts/knowledge-preflight.json`。
- 高风险任务（烧录、OTA、发布验证、正式证据）要求 `service.freshness=fresh`；stale 或不可达返回 `BLOCKED_KB_STALE` / `BLOCKED_KB_UNAVAILABLE`，停止执行。
- 只读分析可用 `--allow-stale`，但必须记录 warning，不得写成已验证结论。
- 查询无命中记录 `NO_KNOWLEDGE_HIT`，不得编造“已有方案”。
- 命中条目必须在 `plan.md` 写 citation；没有 citation 的复用不算知识优先。
## 严格照 lstest 框架执行（强制）

- 结果目录：`result/<YYYYmmddHHMM>/` 时间戳运行目录，内含六项 `serial_logs/`、`burn_logs/`、`tool.log`、`cases.csv`、`results.csv`、`task.json`
- `tool.log` 流水账格式由 lstest 渲染，禁止手写或自拼字段；设备动作走 `artifacts.emit_action()`
- 串口日志名固定：`YYYYmmddHHMM_<被测设备名>_<COM口>_<csk|hisi|other>_<a|b|c|d>.log`
- 时间口径：记录字段与文件名秒级，仅日志流允许毫秒
- 串口生命周期：默认不断开，只有 `TASK_DONE` / `INTERRUPT`
- 禁止自创 `snapshot_*`、`summary_latest.md`、`analysis.*`、`manifest.json`、`monitor/`、`prev_result_*`、`runs/`、`archive_*` 等结构
- 框架缺能力时报 `NEEDS_REVIEW`，不得现场发明新结构
- 收尾门禁（强制）：运行 `python -m lstest.scripts.finish_gate --task-dir <任务目录> --run <运行目录名> --repo-root <repos> --write`，再运行 `python -u lstest/scripts/lstest.py result audit --run-dir <结果目录>`；两者通过才能判 PASS。
- 缺 `gate.json`、`gate.json ok=false`、audit FAIL、六项缺失、`tool.log` 被手改、`task_id` 与任务目录不一致、长跑未到目标轮次时，只能报 `BLOCKED` 或 `NEEDS_REVIEW`。
- 上传 8090/8091 前必须通过 `finish_gate` / `require_pass`；未通过门禁的证据不得上传，也不得作为 candidate/validation 证据。
### 门禁适用范围

| 角色 | 是否需要 repos/ 与同步门禁 |
|---|---|
| 执行层（锦衣卫节点） | **必须**：开工前跑门禁，非 0 即 `BLOCKED_STALE_REPO` |
| 硬件测试台（hardware-bench） | **必须** |
| 协调层（Mika） | 不需要：只创建任务/路由/汇总，不执行设备动作 |
| 六部 / 翰林院（知识、审核） | 不需要：查 8091 知识即可，缺 repos 不阻塞 |

协调层与知识角色若发现 repos 缺失，**不报 BLOCKED**，按「不适用」记录；只有执行层缺 repos 才阻塞。

## 5. 代码与知识来源：canonical Git + SkillHub

### 5.1 Git 是唯一真源

所有平台组件、Skill、工具都从 canonical 仓库取，不在节点上「顺手改一份」。

| 环节 | 工具 | 规则 |
|---|---|---|
| 取代码 | `git`（节点级凭据） | 任务里只 clone/pull，不硬编码 token |
| 分发 Skill | `skillhub-sync` | 以 `manifests/canonical.json` 为准 |
| 判断本机状态 | `skillhub-sync status --json` | 七状态，见下 |

**模板不复述 Skill 清单**。清单只在 `skillhub-sync` 的 `manifests/canonical.json` 里维护一份，
复述必然漂移。需要清单就运行 `skillhub-sync status --json` 读实时结果。

### 5.2 SkillHub 七状态与处置

| 状态 | 含义 | 处置 |
|---|---|---|
| `IN_SYNC` | 本机与 canonical 一致 | 无 |
| `UPDATED` | 本次已同步到新版 | 记录版本变化 |
| `OUTDATED` | canonical 有新版本 | 按需 `apply` |
| `ABSENT` | 本机没装 | 按需 `apply` |
| `LOCAL_DRIFT` | 本机文件被改过 | **绝不覆盖**，先人工判断，见 5.3 |
| `PRIVATE_SKILL` | 私有库，需凭据 | 无凭据即跳过，不报错 |
| `REMOTE_UNREACHABLE` | 远端不可达 | 用 tarball 通道或换网络，不重试到天荒地老 |

### 5.3 LOCAL_DRIFT 保护

`LOCAL_DRIFT` 意味着**本机有人改过文件**。`apply` 永不覆盖它。判断顺序：

1. 改动是否应该回流 canonical？应该 → 走 PR，不直接推 main。
2. 改动是本机临时实验？→ 记录到任务日志后 `adopt` 或丢弃。
3. 判断不了 → **停下来问人**，不要「先覆盖再修」。

### 5.4 按需同步，不做常驻

同步只在三种时机发生：任务开始前、依赖变更后、人工触发。
不要装常驻守护进程反复 pull——它会在你真机跑测时把代码换掉。

---

## 6. 资产、结果与 1006

### 6.1 存储节点目录布局

存储节点的目录是契约的一部分，不要自己发明新路径：

```
/srv/storage/ark/
  env/                                     # 环境变量真源（受控分发）
  results/<node>/<project>/<run_id>/        # 执行结果
  receipts/<node>/<project>/<run_id>/       # 回执与证据
  artifacts/                                # 公共资产（语料、固件、工具包）
  _quarantine/                              # 校验失败的产物
```

`run_id` 形态见 ark-archive 契约。归档走 `scp` / `rsync`，不走自建脚本。

### 6.2 1006 资产

1006 节点存放设备侧资产。资产文件名、大小、sha256 三项必须同时记录，
只有文件名不算证据。

**本机不可达时的正确动作顺序**：

1. 本机访问失败 → 记录失败原因（超时 / 拒绝连接 / 认证失败）。
2. **委派给可达的节点执行**（子 issue 或协调者派发），由它取件并回传 sha256。
3. 全部节点都不可达 → 记为 `BLOCKED`，写清尝试过哪些端点。

**禁止的结论**：「系统不存在」「资产不存在」「该功能未实现」。
你没连上，只证明你连不上，不证明东西不存在。这条规则写在这里，是因为它已经被违反过。

### 6.3 多来源取件：走 asset-tools

资产来源有六类，统一用 `asset-tools` 取，不要为每一种来源手写一套脚本。

| 来源 | 适配器 | 关键约束 |
|---|---|---|
| 本机目录 | `local` | 只读，不移动原文件 |
| HTTP | `http` | 校验 sha256，不信 `Content-Length` |
| 对象存储 | `oss` | 凭据只从环境变量读 |
| 节点存储 | `node_storage` | 走存储节点，不自拼 scp |
| 邮箱 | `email` | 委派 `qw-email-handle`，**不碰 IMAP/SMTP，不读邮箱密码** |
| NAS | `nas` | 委派 `fileball`，同样只用它的 `list` / `get` |

规则：

- **默认 dry-run**，`--apply` 才落盘。先看清单再动手。
- 缓存按内容寻址（sha256），命中即复用。
- sha256 不符 → 进 `_quarantine/`，**绝不覆盖**已有文件。
- 所有日志、manifest、异常输出都过脱敏（`redact`），不让凭据漏进文本。

---

## 7. 任务闭环

一个任务在系统里走七步，**每一步都有产物，缺一步闭环就断**：

```
ark-dispatch  →  执行  →  检查点 WAL  →  ark-archive  →  receipt  →  ark-kb  →  下一轮 dispatch
   选能力         干活     逐事件追加        归档          回执       沉淀          复用
```

检查点不是「收工才写」：从 `EXECUTION_CHECK` 起，每个生命周期事件都先落一份 append-only 检查点，
失败、中断、崩溃同样留痕，收工只做聚合与关闭 outbox（见第 16 节）。

### 7.1 派发：`ark-dispatch`（只决策，不执行）

```bash
python scripts/dispatch.py plan --request request.json --out plan.json
python scripts/dispatch.py check --plan plan.json
```

- 输出：技能选择顺序，每步带 `entry` / `gate` / 失败退出码 / 回滚方式 / 证据引用。
- 只读：不联网、不碰设备。缺快照直接 fail-closed（退出码 3）。
- 计划里的 `confidence: low` 必须人工确认后再执行（例如未知设备型号）。

### 7.2 执行

按 plan 顺序执行，每步记录命令、退出码、产物。退出码语义见第 8.3 节。

### 7.3 归档：`ark-archive`

产出 `run.receipt.v1` 回执，写入结果与证据。回执必填字段：

| 字段 | 说明 |
|---|---|
| `schema` | 固定 `run.receipt.v1` |
| `run_id` | 运行标识 |
| `task` / `skill` / `skill_version` | 做了什么、用哪个能力、哪个版本 |
| `scope` | `device` / `project` / `firmware` / `platform` |
| `result` | `pass` / `fail` / `blocked` / `invalid` / `needs_review` |
| `totals` | 轮次、时长、识别数、失败数、归档文件数与字节数 |
| `failures[]` | `name` / `reason` / `attribution`（device / corpus / tool）/ `evidence[]` |
| `bugs_found[]` | 本次发现的缺陷 |
| `evidence_dir` / `evidence_sha256` / `evidence_files[]` | 证据目录、整体摘要、逐文件摘要 |
| `lessons[]` / `confidence` | 教训与置信度（high / medium / low） |
| `started_at` / `ended_at` | 时间字段，第 8 节口径 |
| `archive` | `node` / `project` / `storage_root` / `archived_at` / `manifest_sha256` |

**失败必须带归因**。写成「测试失败」的回执等于没写：要能回答「是设备、语料还是工具的问题」。

### 7.4 沉淀：`ark-kb`

沉淀在任务生命周期内逐事件发生，不是收工一次性动作：每个 `EXECUTION_CHECK` / `STAGE_FINISHED` /
`BLOCKED` / `FAIL` / `NEEDS_REVIEW` / `WATCHDOG_*` / `MANUAL_CANCEL` / `RUNTIME_CRASH` 都先写检查点，
再由 outbox 异步归档、入库并 query-back。四类条目仍是 `bug` / `knowledge` / `method` / `run`。
每条都能被 `ark-dispatch` 引用为证据，形成「上次这么干有效/无效」的记忆。

### 7.5 下一轮

下一轮 dispatch 读 KB 与 registry 决定怎么走；run 启动时先扫一遍 WAL，把上一次中断未关闭的
outbox 用 `RECOVERY_REPLAY` 补发，再开始新知识。**闭环的标志是下一轮能引用上一轮**，不是「这次跑完了」。

### 7.6 代码测试通过 ≠ 真机验证通过

单元测试绿了只能说明代码没坏。真机结论只能来自真机执行 + 可追溯证据。
不要把「测试通过」写成「功能验证通过」。

---

## 8. 时间口径

全平台统一 **北京时间（UTC+8）、无时区标记**。这是硬契约，不是风格偏好。
节点分布在不同时区、不同 `TZ` 设置，一旦用本地时间，跨节点台账永远对不齐。

### 8.1 唯一允许的形态

| 用途 | 格式 | 示例 |
|---|---|---|
| 一切时间字段（人读 / 机器读 / 排序） | `YYYY-MM-DD HH:MM:SS` | `2026-11-10 19:04:31` |
| 文件名里的时间戳（标识符，不是时间字段，如日志文件名） | `YYYYMMDD-HHMMSS` | `20261110-190431` |

### 8.2 禁止事项

- 用字母 `T` 分隔日期与时间；
- 用 `Z` 后缀表示 UTC；
- 任何数字时区偏移（如 `+0800`、`+08:00`）；
- 任何等价的带时区序列化，含毫秒的带时区串同理；
- 用节点本地时区生成时间。

唯一例外：外部系统返回的原始时间串可原样保留，但字段名必须带 `raw_` 前缀
（例如 `raw_started_at`），且**不得用于排序或比对**。

### 8.3 实现与退出码

时间只有一个来源：固定 UTC+8 时区对象的 `datetime.now(...)`，不读节点本地时区。
格式常量 `FMT_DISPLAY`，校验正则 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$`。
仓库自带 `tools/time_lint.py` 拦截违规形状。

跨契约退出码（全平台一致）：

| 码 | 含义 | 调度策略 |
|---|---|---|
| 0 | OK | 继续 |
| 1 | FAILED | 记录并上报 |
| 2 | USAGE（参数错 / 缺配置 / 缺口令） | 不重试，报人 |
| 3 | NO_SOURCE（来源全挂 / 产物缺失 / 摘要不符） | 换来源重试 |
| 4 | FORBIDDEN（401 / 403 / 安全守卫） | 不重试，报人 |
| 5 | NETWORK（超时 / 连接 / DNS） | 退避重试 |
| 6 | NEEDS_ELEVATION | 提权后重试 |

---

## 9. 凭据与安全

### 9.1 来源

凭据只来自两处：**进程环境变量**，或**受控密钥文件**（权限 600，仅本用户可读）。
节点级配置一次，全节点复用，不要逐个任务配。

### 9.2 变量名清单（只有名字）

```
GITHUB_TOKEN          # GitHub 访问
ACCESS_KEY_ID         # 对象存储 AK
ACCESS_KEY_SECRET     # 对象存储 SK
LSTTS_TTS_TOKEN       # TTS 服务
EMAIL_PASSWORD        # 邮件（仅由邮件工具消费）
NAS_ACCOUNT           # NAS 账号
NAS_PASSWORD          # NAS 密码
STORAGE_HOST          # 存储节点
STORAGE_USER          # 存储节点用户
STORAGE_PASSWORD      # 存储节点口令
```

这十个名字就是全部。**值不出现在本模板、不出现日志、不出现回执、不出现 issue 评论、
不出现 git 提交、不出现 OSS 对象内容里。**

### 9.3 硬性禁止

- 不把凭据写进 `instructions`、`plan/`、`result/`、`receipts/`。
- 不把凭据拼进 URL：账号口令嵌进地址的写法一律禁止（无论用什么协议前缀）。
- 不在命令行参数里传口令（用 `--pass-stdin` 或环境变量）。
- 能力探测只输出**键名**与缺失键，永不输出值。
- 所有对外文本过脱敏；发现疑似泄漏 → 立即停止任务、上报、轮换该凭据。

### 9.4 审批边界

以下五类操作**必须先取得明确批准**（"同意/可以/批准"字样），没有就是没批准：

| 操作 | 需要的材料 |
|---|---|
| 推送代码（含 push 到功能分支之外的任何地方） | 变更清单、目标分支、回滚方式 |
| 对外发布（OSS 上传、公开链接、对外公告） | 文件清单、sha256、对象路径、可见性、回滚 |
| 真机操作（刷机、断电、批量测试） | 设备清单、命令、影响范围、恢复方式 |
| 删除文件 | dry-run 清单、白名单路径、预计释放空间 |
| 修改权限 / ACL | 改前改后对比、影响账号 |

只读巡检不需要审批。**"默认 dry-run" 是所有写操作的默认姿势**，不是可选项。

---

## 10. 监督契约

没有监督的执行 = 无法区分「在跑」和「卡住」。五条规则，全部强制执行。

### 10.1 `EXECUTION_CHECK`（开跑第一句）

必须报告：`issue_id`、`run_id`、`agent_id`、`runtime_id`、`started`（YES/NO）、
当前阶段、第一个动作、第一件产物。

**没有真实 run、没有产物时，不许说 started=YES。** 声称已执行但拿不出运行证据，
比坦白没开始更严重。

### 10.2 `PROGRESS_5M`（每 5 分钟）

报告：状态（`RUNNING` / `QUEUED` / `BLOCKED` / `NEEDS_REVIEW`）、当前阶段、
最近 5 分钟做了什么、产物（没有就写 NONE）、测试/扫描结果、下一步。

产物列写 NONE 是合法的；**编一个产物路径是非法的**。

### 10.3 `STATE_DRIFT`（状态与事实不符）

issue 状态说 `in_progress`，但实际没有活跃运行 → 就是漂移。
发现即纠正，并在评论里说明纠正原因。看板必须反映事实，不是愿望。

### 10.4 `RUNNING_NO_EVIDENCE`（说在跑但没证据）

状态显示在跑，但既无 run 记录也无新增产物 → 判定为假运行。
处理：置为 `blocked`，说明阻塞点。

### 10.5 禁止 background-and-yield

不允许「把任务丢到后台然后结束这一轮」。本轮退出即任务终结，
后台工作会被孤立、结果丢失、回执发不出去。

正确做法：需要结果就**前台阻塞等到结果**；需要等待外部系统就记下证据后结束本轮，
由平台唤醒机制接手，不要自己挂着等。通道层面另见第 11 节：无可见窗口、非交互、日志落 `logs/`，
三者缺一即视为没有可观测执行。

### 10.6 检查点先落盘（`ark.checkpoint.v1`）

`EXECUTION_CHECK` / `STAGE_FINISHED` / `BLOCKED` / `NEEDS_REVIEW` 以及 watchdog、取消、崩溃判定，
在写事件流**之后、做别的动作之前**追加一条检查点到 `receipts/outbox/checkpoints-<YYYYMMDD>.jsonl`。
先落盘再归档/入库：归档失败、知识库不可达、进程被杀，检查点都还在，下一次 run 可恢复重放。
只写检查点不写事件流，或反过来，都算证据链断裂。

---

## 11. 执行通道与窗口

规则先于命令：**通道选错，后面的证据全部作废**。本节对所有平台强制，不是 Windows 专属建议。

### 11.1 三条判据

| 判据 | 要求 | 判定方式 |
|---|---|---|
| 无可见窗口 | 执行期间不得出现 PowerShell、cmd、Windows Terminal、conhost 等任何桌面窗口或控制台 | **启动前**从命令形态确认，不靠事后观察 |
| 非交互 | 不得等待人工输入；口令、确认、分页一律禁用 | 命令必须带非交互参数（见 11.2、11.3） |
| 可观测 | stdout 与 stderr 重定向到任务目录 `logs/`，且有 run 记录 | 无日志即无证据，按 10.4 判定 |

**「后台运行」不等于「隐藏窗口」。** 命令丢到后台但窗口照样弹出来，是违规；
窗口隐藏了但输出丢弃，同样是违规。两者都不满足「无窗口 + 可观测」这一条门禁。

### 11.2 Windows

| 项 | 要求 |
|---|---|
| 允许通道 | 已有 Agent / 守护进程的隐藏执行入口；`powershell -NoProfile -NonInteractive -Command` 且由无控制台的父进程启动；`ssh -T -o BatchMode=yes` |
| 输出 | 每条命令追加 `*> <任务目录>\logs\<名称>.log`（或 `1> … 2>&1`） |
| 禁止 | 交互式 `ssh`（无 `-T`、无 `BatchMode`）、`powershell -NoExit`、`cmd /k`、`start`、`wt`、`conhost` |
| 禁止未验证包装器 | `Start-Process`、`Win32_Process.Create`、任何「先起进程再看有没有弹窗」的脚本包装器——它们无法证明窗口隐藏 |
| 无法保证隐藏 | 立即报 `BLOCKED_EXECUTION_CHANNEL` 并停止；**不得先执行再观察是否弹窗** |

### 11.3 Linux / macOS

| 项 | 要求 |
|---|---|
| 允许通道 | 非交互 SSH / Agent 通道：`ssh -T -o BatchMode=yes <host> '<命令>'` |
| 输出 | `> <任务目录>/logs/<名称>.log 2>&1`；远程命令的输出同样落回任务目录 |
| 禁止 | 交互式 shell、需要 tty 的 `sudo` 提示、不带 `BatchMode` 的 `ssh` |
| 后台 | 不可观测后台任务不得 background-and-yield（10.5）；要么在顶层 run 内前台收集结果，要么交回平台持久唤醒 |

### 11.4 反例

| 反例 | 为什么违规 |
|---|---|
| 用 `Start-Process powershell` 起任务，再截图证明「没弹窗」 | 已经弹过了；判据是启动前证明，不是事后目测 |
| `ssh host "cmd"` 不带 `-T -o BatchMode=yes` | 可能挂在密码或 tty 上，结果不可观测 |
| 命令输出只打在控制台 | 日志缺失 → `RUNNING_NO_EVIDENCE` |
| 起后台进程后结束本轮「等它跑完」 | background-and-yield，本轮退出即任务终结 |
| 「以前这么干没弹窗」当作证据 | 未验证通道不因一次偶然成功变成合规 |

### 11.5 profile 字段

```json
"execution_channel": {
  "mode": "hidden-background",
  "no_visible_terminal": true,
  "non_interactive": true,
  "stdout_redirect": "logs/",
  "stderr_redirect": "logs/",
  "forbidden_launchers": ["Start-Process", "Win32_Process.Create", "conhost", "wt", "powershell -NoExit"],
  "require_batch_mode": true,
  "launch_record": "logs/launch.json",
  "unverifiable_action": "BLOCKED_EXECUTION_CHANNEL",
  "background_and_yield": "forbidden"
}
```

### 11.6 启动记录：`logs/launch.json`

启动器（或降级时的 agent 自身）必须在进程创建后立刻写 `logs/launch.json`，字段固定：

```json
{
  "task_id": "NOAH-63",
  "pid": 8524,
  "parent_pid": 16660,
  "cwd": "<任务目录>",
  "stdin": "NUL",
  "stdout": "logs/stdout.log",
  "stderr": "logs/stderr.log",
  "window_count": 0,
  "main_window_handle": 0,
  "launcher": "noahsark-task-launcher-v1",
  "hidden_verified": true,
  "exit_code": null,
  "created_at": "2026-11-12 10:00:10"
}
```

- `hidden_verified` 只能来自可复现证据（`MainWindowHandle == 0`、EnumWindows 无该 PID 顶层窗口、无交互 stdin），**不能**由「看起来没弹窗」推断。
- 没有启动器可用时，`launcher` 写 `none`、`hidden_verified` 写 `false`，并按 `BLOCKED_EXECUTION_CHANNEL` 处理；不得把 `false` 当成「大概率没事」继续跑。

`no_visible_terminal` 在 Windows 上必须为 `true`，`non_interactive` 全平台必须为 `true`。
`verify-template.py` 独立校验这三项：缺字段、为假、或命令判据不过，都判定整包不合规。

---

## 12. 新建工作区验收

一个新工作区（新节点、新 workspace）必须跑完下面八项，产出 `ark.agent-onboarding.v1` 回执，
才算这个智能体可用。

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 模板完整性 | `verify-template.py` 退出码 0，sha256 与 manifest 一致 |
| 2 | profile 合法 | 必填字段齐全，枚举值在范围内 |
| 3 | 时间口径 | `time_lint` 干净，时间字段符合第 8 节 |
| 4 | 凭据就位 | 必需键名存在于环境，**只报键名与缺失项** |
| 5 | 任务目录 | 第 4 节的固定根存在且可写，`<tasks-id>` 目录含 `plan.md`、`manifest.json` 与五个子目录，`init` 幂等 |
| 6 | 来源可达 | 至少一个 Git 通道可用；SkillHub 状态可读 |
| 7 | 存储可达 | 存储节点连通；不可达则记录端点与失败原因，不判定「不存在」 |
| 8 | 执行通道 | 第 11 节可证：无可见窗口、非交互、输出落 `logs/`；证明不了即 `BLOCKED_EXECUTION_CHANNEL` |

### 12.1 回执字段 `ark.agent-onboarding.v1`

```json
{
  "schema": "ark.agent-onboarding.v1",
  "workspace": "workspace-name",
  "agent_name": "方舟+角色",
  "profile_version": "agent-profile.v1",
  "template_version": "1.1.0",
  "template_sha256": "<模板文件摘要>",
  "verified_at": "2026-11-11 10:30:00",
  "runtime": { "agent_id": "...", "runtime_id": "...", "model": "..." },
  "checks": [
    { "name": "template-integrity", "result": "pass", "evidence": "verify-template.py exit 0" },
    { "name": "execution-channel", "result": "pass", "evidence": "no_visible_terminal=true, non_interactive=true, 日志落 logs/" }
  ],
  "result": "pass",
  "notes": ""
}
```

`result` 取值 `pass` / `fail` / `blocked`。任何一项 `fail` → 整体 `fail`，不许「其他都过了就算过」。
`blocked` 必须写清阻塞原因与下一步。

### 12.2 校验命令

```bash
python3 verify-template.py --dir . --manifest manifest.json --json
```

---

## 13. 反模式清单

| 反模式 | 正确做法 |
|---|---|
| 把 NoahsArk 当成「一堆 Skill」 | 它是任务闭环平台，先想闭环再想能力 |
| `instructions` 和 `description` 混着写 | 长契约进 instructions，一句话进 description |
| 硬件台架并发 > 1 | 设备独占，串行执行 |
| 每台机器改一份代码 | canonical 仓库 + profile / adapter |
| 覆盖 `LOCAL_DRIFT` 文件 | 先判断回流还是丢弃，判断不了问人 |
| 连不上就判定「系统不存在」 | 委派可达节点，全不通记 `BLOCKED` |
| 把凭据写进 issue 评论「方便复现」 | 只写变量名，值走环境 |
| 声称 started=YES 但没 run | 先拿到运行证据再报 |
| 后台跑任务然后结束本轮 | 前台等到结果，或交回平台唤醒 |
| 先执行再观察是否弹窗 | 启动前证明通道无窗口、非交互；证明不了报 `BLOCKED_EXECUTION_CHANNEL` |
| 用 `Start-Process` / `Win32_Process.Create` 包装命令 | 只用已验证的隐藏通道，未验证包装器不能当证据 |
| 把交互式 `ssh` 当执行通道 | `-T -o BatchMode=yes`，输出落任务目录 `logs/` |
| 命令输出只打在控制台 | 重定向到任务目录 `logs/`，无日志按无证据处理 |
| 代码测试绿了就报「验证通过」 | 真机结果只能来自真机执行 |
| 目录名带毫秒/时区/时间戳后缀 | 目录名只用 `<tasks-id>` |
| 没有 run 记录就报 `started=YES`，或缺 `EXECUTION_CHECK` 直接开工 | 先落事件流再动手，没 run 只能 `started=false` |
| 把候选回执当正式证据驱动 `ark-kb` 消费 | 只允许 `formal` + active 驱动 preflight / recovery / stop_rules，`candidate` 仅作提示 |
| 任务结束才写知识，失败/中断就不写 | 每个生命周期事件先落检查点，失败、取消、崩溃同样留痕 |
| 直接写 ark-kb 再补本地 | 先写 append-only WAL，再归档/入库；失败由 outbox 重放 |
| 同一事实在多个项目各存一份 | 一条 canonical 条目 + `derived_from` 引用，不复制孤岛 |
| 项目条目覆盖全局事实 | 项目层只加 `exceptions` / `applies_to` 并写 `reason` |
| 只跑本地结果就报 PASS / 无知识价值静默跳过 | 补齐 outbox 与 delivery 状态位；无知识价值必须 `NO_KB_REQUIRED` 并给出原因 |
| 任务直接对 1006 原件做重采样/增益 | 只在任务副本上派生：原件留在 `assets/tts/original/`，结果写 `work/audio/` 或 `result/audio/` |
| 只按文本命中就复用、忽略音色/模型/参数 | 按完整 cache key 命中，六项复用条件全满足才算命中 |

---

## 14. 状态机与阶段门禁

平台只提供 Issue 与 Run 两个状态机，门禁必须落在这两个状态机之上，不能假设平台有服务端门禁、没有的能力用事件流和唤醒补齐。

### 14.1 Issue 状态机（人看的那条线）

| 状态 | 含义 | 谁能写 |
|---|---|---|
| `todo` / `backlog` | 待开工 / 暂存 | 人、调度方 |
| `in_progress` | 正在做，本轮产出属于本 issue | agent 开工即写 |
| `in_review` | agent 已交付，等验收 | agent 交付后写 |
| `done` | 验收通过 | **只有人能写**，agent 不得自己置 done |
| `blocked` | 缺外部条件，已写明需要谁做什么 | agent 或人 |
| `cancelled` | 作废（重复单用 `--duplicate-of` 关联原件） | 人、调度方 |

agent 只写 `in_progress` / `in_review` / `blocked` 三个值。仅回答问题、没有产出本 issue 交付物时，**不改状态**。

### 14.2 Run 状态机（机器那条线）

| 状态 | 含义 |
|---|---|
| `queued` | 已入队，尚未派发 |
| `dispatched` | 已派发，等待 runtime 接单 |
| `waiting_local_directory` | 等待本地工作目录就绪 |
| `running` | 正在执行 |
| `completed` / `failed` / `cancelled` | 终态 |

判定「有没有在跑」只看 run 记录：`multica issue runs <issue-id> --output json` 的 `status` / `started_at` / `completed_at` / `attempt`。
**没有 run 记录就不许写 `started=YES`。** 终态 run 而 issue 仍 `in_progress`，就是 `STATE_DRIFT`。

### 14.3 stage：整数，不是里程碑对象

`stage` 是 issue 上的整数字段，平台**没有** milestone 对象；不要把 stage 写成里程碑、标签或目录名的一部分。

- 顺序推进用 stage 编号表达，子 issue 用 `--stage N` 归组。
- 阶段 barrier 用 `multica issue wakeup create --until-children-done --stage N`；它只表达「子 issue 都结束了」，**不表达「都验收通过」**，后者仍要人判。
- stage 与 run 的关联键是 `run_id`，不是标题、不是时间。

### 14.4 门禁事件流：`run-state.v1`

四个门禁事件的机器可读真源是任务目录下的事件流，一行一个 JSON：

```text
<任务目录>/receipts/events/gates-<YYYYMMDD>.jsonl
<任务目录>/receipts/stage-index.json     # run_id / stage / 事件序号索引
```

行格式由同目录 `run-state.v1.json` 定义（`ark.run-state.v1`），**五个事件**：

| 事件 | 必填字段 | 时机 |
|---|---|---|
| `EXECUTION_CHECK` | `schema` `event` `run_id` `issue_id` `agent_id` `runtime_id` `started` `stage` `at` `first_action` `first_artifact`；可选 `workdir` `preflight` | 开工前，第一个动作之前 |
| `PROGRESS_5M` | `schema` `event` `run_id` `issue_id` `stage` `at` `status` `last_5m_action` `artifacts_state` `artifacts` `next_step` | 每 5 分钟 |
| `STAGE_FINISHED` | `schema` `event` `run_id` `issue_id` `stage` `at` `result` `evidence` `rollback` `next_stage` | 一个 stage 收尾 |
| `BLOCKED` | `schema` `event` `run_id` `issue_id` `stage` `at` `code` `reason` `needs` `next_step` | 一发现缺条件就写 |
| `FINAL_RECEIPT` | `schema` `event` `run_id` `issue_id` `stage` `at` `result` `receipt_path` `receipt_sha256` `archive_path` | 正式回执落地后 |

约束：

- `at` 用北京时间、秒级、无时区标记（`YYYY-MM-DD HH:MM:SS`）。
- `PROGRESS_5M.status` 枚举 `RUNNING` / `QUEUED` / `BLOCKED` / `NEEDS_REVIEW`；`artifacts_state=NONE` 时 `artifacts` 必须为空并写 `no_artifact_reason`，**编造路径视为失败**。
- `EXECUTION_CHECK.preflight` 是预检**结果**，与事件本身（开工**声明**）不是一回事。写了 `preflight` 就必须写满 7 项布尔检查，顺序固定：`runtime_online` `agent_runtime_match` `workdir_policy` `plan_present` `launcher_available` `hidden_execution_capable` `device_preflight`，另带 `status`（`passed` / `blocked`）、`checked_at`、`checker_version`。任一为 `false` 时 `status` 必须是 `blocked`，并且紧接着写一条 `BLOCKED` 事件。
- `BLOCKED.code` 枚举：`BLOCKED_SOURCE_MISSING` / `BLOCKED_EXECUTION_CHANNEL` / `BLOCKED_WORKDIR_POLICY` / `BLOCKED_APPROVAL_REQUIRED` / `BLOCKED_PLAN_INCOMPLETE`。项目 profile 层的专有码（串口、声卡、存储、运行器退出/卡死等）不扩展枚举，写进 `reason` 前缀，由下述映射表归一：

| 项目层说法 | 归一到 | 说明 |
|---|---|---|
| `BLOCKED_HIDDEN_EXECUTION` | `BLOCKED_EXECUTION_CHANNEL` | 同一件事，平台层用后者 |
| `BLOCKED_PLAN_INIT` / `BLOCKED_PLAN_MISSING` / `BLOCKED_PLAN_INVALID` | `BLOCKED_PLAN_INCOMPLETE` | 细节写进 `reason` |
| `BLOCKED_SERIAL` / `BLOCKED_AUDIO` / `BLOCKED_STORAGE` | `BLOCKED_EXECUTION_CHANNEL` 之外的**项目 profile 阻断** | 归为项目层，仍要发 `BLOCKED` 事件并在 `reason` 写明 `project:<code>` |
| `RUNNER_EXITED` / `RUNNER_STALLED` / `RESULT_INCOMPLETE` | 症状码 `WATCH_*` | 是 watchdog 症状，不是阻断码 |
- 事件流缺 `EXECUTION_CHECK` 就开工，按「无证据」处理，直接置 `BLOCKED`。
- 每条门禁事件写入事件流后，立刻追加一条 `ark.checkpoint.v1` 检查点（第 16 节）。watchdog 的四条症状对应 `WATCHDOG_*` 触发；取消与进程崩溃分别补 `MANUAL_CANCEL` / `RUNTIME_CRASH`，由下一次 run 的 `RECOVERY_REPLAY` 扫描补发。
- `plan.md` 的同名块与 issue 评论是同一事实的投影，三者不一致时以事件流为准，并立刻补一条修正事件。

### 14.5 阶段推进与回滚

- 每个 stage 必须能**独立回滚**：`STAGE_FINISHED.rollback` 写清回滚动作（改回哪个 commit、停哪个服务、删哪个新产物）。
- 回滚**不删除旧证据**：旧日志、旧回执、旧事件流一律保留，覆盖写入视为破坏证据。
- 阶段产物没落地、验收没通过，`result` 只能写 `FAIL` / `BLOCKED` / `NEEDS_REVIEW`，不许写 `PASS`。

### 14.6 Watchdog：三通道交叉验证

Watchdog 的**采样**节奏是 10–30 秒（进程、`status.json`、`rounds.jsonl` 行数、日志与 PCM mtime、设备链路、磁盘、milestone 文件、`runner_exit.log`）；**上报**节奏仍是每 5 分钟的 `PROGRESS_5M`。采样快、上报慢，两者不要混为一谈。

单看一个通道会误判，三个通道同时看：

| 通道 | 观察对象 | 判据 |
|---|---|---|
| C1 评论 | 最近一条 `EXECUTION_CHECK` / `PROGRESS_5M` 时间 | 超过 5 分钟无新事件 → 可疑；超过 15 分钟 → `STATE_DRIFT` |
| C2 run 记录 | `status` / `started_at` / `completed_at` | 无 run 却声称在跑 → `RUNNING_NO_EVIDENCE`；终态 run 而 issue 仍 `in_progress` → `STATE_DRIFT` |
| C3 产物 | `receipts/events/` 与 `result/` 的 mtime | 有 run 但无新产物 → `RUNNING_NO_EVIDENCE`，置 `blocked` |

症状码：`WATCH_QUEUED_STALE` / `WATCH_RUNNING_NO_EVIDENCE` / `WATCH_STATE_DRIFT` / `WATCH_DELIVERY_INCOMPLETE` / `WATCH_CHANNEL_UNVERIFIABLE`。

`delivered_comment_ids` 为空**不能**证明没交付（历史 run 存在已交付但列表为空的情况），必须回看评论正文。
优先用平台唤醒（`multica issue wakeup create`，事件/条件/定时三种）代替自建轮询；唤醒规则只在本 issue 上生效，不支持跨 issue 订阅。

---

## 15. 回执分层与闭环

### 15.1 三层回执

| 层 | 路径 | 检查点质量 | 说明 |
|---|---|---|---|
| 正式 | `receipts/run.receipt.json` | `formal` | 字段满足 `run.receipt.v1`，证据哈希可复算 |
| 候选 | `receipts/candidates/` | `candidate` | 结论待确认、证据不全、或只跑了部分设备 |
| 证据缺口 | `receipts/evidence-gaps/` | `evidence_gap` | 明确记录缺什么证据、为什么缺 |

三层都产生检查点，区别只在 `quality`：`formal` 可驱动 dispatch，`candidate` 仅提示，`evidence_gap` 不消费。
三层用 `run_id` 关联，**不新增 schema 字段**：`run.receipt.v1` 与 `manifest.v1.json` 都是 `additionalProperties: false`，加字段会破坏既有校验与 1142 条测试。
`receipt_layers.reflow_source=formal-only` 约束的是归档回执本身；检查点 WAL 覆盖三层，两者不冲突。

### 15.2 闭环顺序

```text
执行 → 证据落 result/ 与 logs/ → 逐事件写检查点 WAL（receipts/outbox/）
     → ark-archive 归档 + manifest.v1.json
     → 每个 checkpoint 归档/入库 + query-back → outbox 关闭
     → FINAL_RECEIPT 只做聚合 → 下一轮 ark-dispatch 派发
```

- 归档只复制、不搬走；`source_dir` 原样保留。
- 检查点先落盘再归档/入库；归档或入库失败重试，事件本身不丢。
- 同一 `checkpoint_id` 重复 append 直接跳过，不新建条目、不重复入库。
- 没有任何检查点就声称交付，按无证据处理，不得判 PASS。

### 15.3 验收与审批

- 每个 stage 验收要有：证据路径、复现命令、失败项清单；缺一即 `NEEDS_REVIEW`。
- 四类动作分开审批：**代码**（推分支/开 PR）、**配置**（节点环境变量、凭据落盘）、**模板**（发布新版本）、**OSS 对外发布**。一类批准不能顶另一类。
- 默认 `dry-run`：先出清单和 diff，拿到明确「同意/可以/批准」再执行。

---

## 16. 知识同步（事件驱动检查点）

知识同步不是收工才做的一次动作，而是贯穿任务生命周期的**逐事件检查点**。
每次预检、阶段收尾、阻断、失败、待审、看门狗判定、取消、崩溃都先落一份 `ark.checkpoint.v1` 到任务目录 WAL，
再异步归档、入库、query-back；`FINAL_RECEIPT` 只做聚合与关闭 outbox。

### 16.1 为什么不是 end-only

end-only 只覆盖「任务正常结束」，代价是把最贵的失败经验丢在死路上：任务被阻断、阶段失败、人工取消、进程崩溃。
v2 把回流绑定到**生命周期事件**，而不是「结束」。中断来源分七类：

| # | 中断来源 | 典型表现 | 谁写检查点 |
|---|---|---|---|
| 1 | 执行阻断 | 缺源 / 缺通道 / 缺审批，已发 `BLOCKED` | 执行者立即写 |
| 2 | 阶段失败 | `STAGE_FINISHED.result=FAIL` | 执行者立即写 |
| 3 | 待审 | 验收缺证据，转 `NEEDS_REVIEW` | 执行者立即写 |
| 4 | watchdog 判定 | 无证据 / 状态漂移 / 超时 / 心跳丢失 | watchdog 判定即写 |
| 5 | 人工取消 | 平台取消 run，执行者来不及收尾 | 恢复器或下一次 run 扫 WAL 补写 |
| 6 | 运行时崩溃 | 进程被杀、节点掉线 | 下一次 run 扫描 WAL 补写 |
| 7 | 恢复重放 | 上一次 outbox 未关闭 | 下一次 run 启动时补发 |

失败同样是有价值的知识：`BLOCKED` / `FAIL` 只要有现象、attempts、证据，就可以是 `formal` 的 bug 或 method 条目，
但 `outcome` 永远不得写 `PASS`。

### 16.2 检查点事件与 WAL

路径固定，全部在任务目录内：

| 用途 | 路径 | 规则 |
|---|---|---|
| WAL | `receipts/outbox/checkpoints-<YYYYMMDD>.jsonl` | 一行一个 JSON，只追加，永不改写、永不删除 |
| outbox 索引 | `receipts/outbox/outbox.json` | 每个 checkpoint 一行状态，可从 WAL 重建 |
| 归档副本 | `receipts/outbox/archived/<checkpoint_id>.json` | 归档成功后写入，重试不丢事件 |

必填字段：`schema`、`checkpoint_id`、`issue_id`、`run_id`、`stage`、`event_seq`、`trigger`、`at`、
`quality`、`scope`、`summary`、`evidence`、`outbox`。

- `schema` 固定 `ark.checkpoint.v1`；`at` 用北京时间秒级、无时区标记。
- `summary` 至少写清现象、attempts、排除项与恢复建议；没有证据就写空数组，**编造路径视为失败**。
- **先落盘再归档/入库**：检查点成功写入磁盘之前，不许宣称该事件已交付。

### 16.3 12 个触发器

`trigger` 是封闭枚举，顺序固定；`FINAL_RECEIPT` 不是触发器，只做聚合（见 16.9）。

| # | trigger | 何时写 | quality | 是否 formal |
|---|---|---|---|---|
| 1 | `EXECUTION_CHECK` | 预检完成后立即 | 环境 / 能力 / 输入版本 / kb 基线 | 是（仅元数据） |
| 2 | `STAGE_FINISHED` | 每个阶段结束，含 PASS 与 FAIL | 证据完整即 `formal` | 是 |
| 3 | `BLOCKED` | 一发现缺条件就写，不等结束 | 现象 + attempts + 证据齐全则 `formal` | 是（type=bug/method） |
| 4 | `FAIL` | 执行失败立即写 | 同上 | 是（outcome 不得 `PASS`） |
| 5 | `NEEDS_REVIEW` | 验收缺证据转待审时 | 同上 | 是（结论待确认） |
| 6 | `WATCHDOG_RUNNING_NO_EVIDENCE` | watchdog 判定即写 | 从最后已落盘事件构建 | 否，`candidate` |
| 7 | `WATCHDOG_STATE_DRIFT` | 同上 | 从最后已落盘事件构建 | 否，`candidate` |
| 8 | `WATCHDOG_TIMEOUT` | 同上 | 从最后已落盘事件构建 | 否，`candidate` |
| 9 | `WATCHDOG_HEARTBEAT_LOST` | 同上 | 从最后已落盘事件构建 | 否，`candidate` |
| 10 | `MANUAL_CANCEL` | 恢复器或下一次 run 扫 WAL 补写 | 证据不完整 `candidate`，完全无证据 `evidence_gap` | 否 |
| 11 | `RUNTIME_CRASH` | 恢复器或下一次 run 扫 WAL 补写 | 同上 | 否 |
| 12 | `RECOVERY_REPLAY` | 下一次 run 启动时 | 补发未完成 outbox，不新建语义条目 | 继承原条目 |

### 16.4 幂等键与重放

```text
checkpoint_id    = sha256(issue_id + run_id + stage + event_seq + evidence_digest)
evidence_digest  = sha256(排序后拼接所有 evidence[].sha256)；无证据时用空串哈希
```

- 同一个 `checkpoint_id` 重复 append → 直接跳过并返回已有状态，不新建条目、不重复入库。
- `event_seq` 在单个 run 内单调递增，重放按原序号复现，不重新编号。
- `RECOVERY_REPLAY` 在下一次 run 启动时扫描 WAL 与 `outbox.json`，补发未完成的归档/入库，
  但**不新建语义条目**：它恢复的是既有检查点的 outbox 状态。
- 恢复扫描是 run 启动的第一步；扫描完成前不开始新阶段。

### 16.5 质量分层与提升

| 情形 | quality | 可驱动 dispatch |
|---|---|---|
| 正常阶段、证据完整 | `formal`（evidence-complete） | 是 |
| `BLOCKED` / `FAIL` / `NEEDS_REVIEW` 且现象、attempts、证据完整 | `formal`（bug / method） | 是（作为恢复建议与 stop rule） |
| 进程崩溃、证据不完整 | `candidate`（evidence-incomplete） | 否，仅作提示 |
| 只有推测、无证据 | `evidence_gap`（no-evidence） | 否 |

- 失败可以为 `formal`（`failure_can_be_formal=true`），但 `outcome` 禁止写 `PASS`。
- 后续 run 补齐证据 ⇒ `candidate → formal`；旧条目 `status=superseded`，`superseded_by` 指向新条目，
  `lineage[]` 保留追溯链。**永不删除历史**。
- 提升只改质量与状态，不改写历史条目的正文。

### 16.6 多作用域与引用

作用域层级由近到远：`run → node → project → device_family → platform → capability → global`。
查询时 `scope_inherit=near-to-far`：先取精确命中，再逐层继承，按 canonical id 去重并保留 `source_level` 与优先级。

- 每条知识必须带 `scope: {level, key, parent}`。
- 项目层只能以「约束 / 例外」影响更广层事实：`project_may_override_global=false`。
- 跨作用域引用固定三种：`derived_from`（来源）、`applies_to`（适用范围）、`exceptions`（例外与理由）。
- **不复制孤岛**：共同内容只存一条 canonical 条目，项目条目引用它，不复制正文。
- 查询结果每条都写来源 `kb:<entry_id>@<commit>`，供 dispatch 写入 `sources[]`。

### 16.7 promotion / demotion（提升与降级）

- 至少两个项目验证通过、且无项目专属字段 ⇒ 生成 promotion candidate，`promote_to` 只能是 `capability` 或 `global`。
- 提升必须经证据与审核（`requires_review=true`），审核前不改变任何 dispatch 消费集合。
- 发现反例 ⇒ 降级：加 `applies_to` 限定或写 `exceptions`（附 `reason`），**不删除历史**。
- 已提升条目被降级时保留原条目并标 `superseded`，`lineage[]` 记录来龙去脉。

### 16.8 查询与消费边界

开工前（第一个动作之前，有派发时由 ark-dispatch 在生成计划前完成）查询 ark-kb，
按 `capability` / `project` / `device` / `firmware` / `profile` 五个维度调用 `query_command`，不新增查询引擎。
结果写 `plan.md` 的 `## 知识查询` 段（人读）与 `run.receipt.json` 顶层 `kb_context`
（机读契约 `ark.kb-context.v1`，含 `queried_at`、`registry_commit`、`hits`、`no_hit`）。

- 只有 `formal` + 非 `stale` / `superseded` + 适用范围匹配的知识可驱动 `preflight` / `recovery` / `stop_rules`。
- `candidate` 只能作为提示，消费方必须标 `needs_confirmation`。
- 每个 checkpoint 入库后单独 query-back（`query_back_per_checkpoint=true`），写 `kb_query_back_status`；
  跨节点暂不可见记 `deferred-with-reason`，不伪造 `pass`。
- 刷新点保留四个：阶段边界（`STAGE_FINISHED` 落盘前）、长任务每 30 分钟、每 100 轮（与 30 分钟取先到者）、
  `registry_commit` 变化；新命中追加到 `refresh_log`，不覆盖首次查询。

### 16.9 outbox 关闭条件与 FINAL_RECEIPT

`receipts/delivery.json` 按 `ark.delivery.v1` 落地，`run.receipt.json` 可选顶层 `delivery` 复制一份。
每个 checkpoint 的 outbox 状态：`archive_status` / `kb_ingest_status` / `kb_query_back_status` / `kb_entry_ids` / `retry`。

outbox 关闭条件（全部满足才可关闭）：

1. 所有 checkpoint 的 `archive_status=ok`；
2. `kb_ingest_status` ∈ {`recorded`, `skipped_no_kb`}；
3. `kb_query_back_status` ∈ {`pass`, `deferred-with-reason`}。

- 任一不满足 → `DELIVERY_INCOMPLETE`，`FINAL_RECEIPT` 只能 `NEEDS_REVIEW`，不许判 `PASS`。
- `FINAL_RECEIPT` 的角色是 `aggregate-close-only`：不产生新知识，只聚合已写检查点、提升质量、关闭 outbox。
  聚合结果就是正式回执 `receipts/run.receipt.json`。
- 无知识价值时禁止静默跳过：写 `kb_ingest_status=skipped_no_kb` 并给 `no_kb_reason`，
  原因只允许 `no-new-knowledge` / `pure-inventory` / `duplicate-of-existing:<entry_id>` / `sensitive-not-indexable`；
  缺失或越界即用法错误（`NO_KB_REQUIRED`），不许判 `PASS`。
- 失败重试最多 3 次，指数退避 1 / 2 / 4 分钟，每次写 `retry.attempts` 与 `last_error`。
- 禁止入库：凭据、原始敏感日志、大文件正文；超过 1 MiB 只登记路径与 sha256。

### 16.10 跨项目共享自测清单

| # | 检查 | 期望 |
|---|---|---|
| 1 | 项目 A 产生 capability 知识，项目 B 同维度查询 | B 命中 A 的 canonical 条目，结果带来源 `kb:<entry_id>@<commit>` |
| 2 | A 写入项目例外后再查 B | B 的结果里没有 A 的 `exceptions` |
| 3 | dispatch 消费集合 | `candidate` / `evidence_gap` 只出现在提示，不进 `preflight` / `stop_rules` |
| 4 | 两个项目引用同一事实 | 只有一条 canonical 条目，其余用 `derived_from` 引用，不复制正文 |
| 5 | promotion 候选 | 至少两个项目验证 + 审核通过才提升到 `capability` / `global` |

## 17. 1006 TTS 音频库（先查库，miss 才合成）

任何需要语音的任务，第一个动作都不是调 TTS，而是**先查 1006 的公共 TTS 音频库**。
库里有满足完整规格的 `formal` 资产就取件复用；只有 cache miss 才允许合成，合成成功后再回填库。
库里的音频原件发布后不可变，任务内的二次处理只碰任务副本。

### 17.1 边界：谁负责哪一段

| 角色 | 职责 | 明确不做 |
|---|---|---|
| 1006 TTS 库 | 存放 `ark.tts-asset.v1` 原件与 `index.json`，发布后只读 | 不合成、不做派生处理 |
| `asset-tools tts-library` | canonical 实现：`key` / `lookup` / `fetch` / `publish` / `verify` / `index`；缓存键、ACL、锁、outbox、query-back 都在这里 | 不合成、不烧录、不存凭据 |
| `tts-runtime` | 唯一合成入口（`synth` / `batch` / `inspect`），引擎 `lstts`（云端 IndexTTS）/ `melotts` / `mock` | 不写 1006、不建库、不做复用判断 |
| `audio-runtime` | 派生处理：重采样、增益、降噪、裁剪、播放、录制 | 只处理任务副本，不改库原件 |
| `ark-kb` | 只索引可搜索资产元数据（asset ID、SHA、作用域、受控位置） | 不存音频本体、不存敏感全文 |
| `lstest` | 测试域，消费任务目录副本 | 不直接读写共享库、不绕过 `tts-runtime` 回填公共库 |

`lstts` 是 `tts-runtime` 的引擎名，不是独立 skill；不得新增 `lstts` skill 名或入口。

### 17.2 目录与不可变

```text
/srv/storage/ark/artifacts/audio/tts-library/
├── index.json                 # 可搜索索引，临时文件 + rename 原子重写
├── locks/tts-<key16>.lock     # 每个 asset_id 一把锁
├── _incoming/tts-<key16>/     # 上传暂存，发布成功才 rename
└── tts-<key16>/
    ├── manifest.json          # ark.tts-asset.v1
    └── <audio_sha256>.wav     # 文件名由内容哈希决定
```

- 资产目录**发布后只读**：禁止原地修改。换模型、换参数、换音色都会得到新 cache key ⇒ 新 asset_id。
- 同一 asset_id 若出现不同 SHA，发布为 `tts-<key16>-v2`，`supersedes` 指向旧 ID，旧目录保留。
- 库根只允许 `asset-tools tts-library` 写；业务任务、`tts-runtime`、`lstest` 只能读库或写自己的任务目录。
- 任何删除（GC / 配额 / 保留策略）都必须单独审批（`gc_requires_approval=true`），任务侧不得删除共享资产。
- 敏感文本默认 `shareable=false`（`sensitive_default_shareable=false`），不进入公共库共享；强行发布会退出码 4。

### 17.3 缓存键：完整规格才算命中

参与计算的字段（缺省显式写 `null`，不允许省略）：

```text
normalized_text, language, voice{speaker|voice_ref_sha256}, engine, model, model_version,
synthesis_params{rate,pitch,style,emotion,speed}, output{container,codec,sample_rate,channels,bit_depth},
normalization_profile
```

- `normalize_text`：Unicode NFKC → 去零宽字符 → 去首尾空白 → 连续空白折叠为单个半角空格。
- `language` 大写（`ZH` / `EN`）；`voice` 只允许 `speaker` 或 `voice_ref_sha256`，禁止把绝对路径写进键。
- `synthesis_params` / `output` 按固定键集输出，未设置的键写 `null`，数值保持 JSON number。
- 确定性序列化：`json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`，UTF-8。
- `cache_key = sha256(canonical_json)`；`asset_id = "tts-" + cache_key[:16]`。
- **禁止只按文本命中**：文本相同但音色、模型、模型版本、采样率任一不同，就是不同资产，必须重新计算 cache key。

### 17.4 任务流程（唯一顺序）

1. 生成 cache key（完整规格，不省略字段）。
2. `asset-tools tts-library lookup --spec <spec.json>` 查 1006 索引；本地任务缓存次之。
   这一步由 `lookup_before_synth=true` 强制：**没有查库结果，不允许开始合成**。
3. 命中且 `quality=formal`、`status=active`、`shareable=true`、完整 cache key 相等、SHA 校验通过、ACL 允许 →
   用 `fetch --dest assets/tts/original --task-dir .` **复制**到 `assets/tts/original/<asset_id>/`。
4. 未命中 → `tts-runtime synth` 到 `work/tts/<asset_id>/`（唯一合成入口，engine 固定 `lstts`）。
5. `inspect` / 质检（可读、非静音、时长合理）。
6. `publish --staging <dir> --task-dir .`：暂存 → 加锁 → compare-and-create → 原子 rename → 重建 index → query-back。
7. 发布失败 → 写 `receipts/outbox/`（pending）；任务继续用本地结果，但**不得声称公共库已更新**。
8. 任务内二次处理 → 只写 `work/audio/` 或 `result/audio/`，并记录 `derived_from_asset_id` 与 `processing_chain`。

- `fetch` 只允许**复制**：禁止硬链接（`hardlink_forbidden=true`）、符号链接、共享可写挂载；落盘后默认置只读。
- `assets/tts/original/` 只放库副本；重采样 / 增益 / 降噪 / 裁剪一律不得写这里。
- 派生资产必须带 `derived_from_asset_id`（`derived_requires_asset_id=true`）；派生资产默认不发布到库，确需登记要单独审批。
- `publish` 必须带 `--task-dir`，用于 outbox 与审计；临时文件不得落在任务目录之外。
- 合成失败不发布；质检失败默认不发布，`--allow-quality-candidate` 可降级为 `candidate` 并留证据。

### 17.5 拒绝矩阵

| 情形 | 处置 | 退出码 |
|---|---|---|
| 命中且六项复用条件全部满足 | 允许取件复用 | 0 |
| `candidate` / `evidence_gap` | 默认拒绝自动复用；`--allow-candidate --confirm` 才可作为任务输入，并在计划与回执注明 | 3 |
| `stale` / `superseded` | 拒绝自动复用；`--include-stale` 仅供人工核查，不进入任务输入 | 3 |
| 损坏（SHA 不符 / 不可读） | 拒绝并隔离记录，重新合成后可发布；不得冒充命中 | 1 |
| 参数缺失 / 键字段不完整 / 缺 `--task-dir` | 用法错误，补齐后重跑 | 2 |
| 敏感文本 `shareable=false` 发布 / ACL 越权 / 路径越界 | 拒绝，outbox 记 `SENSITIVE_DENIED`，库不得新增 | 4 |
| 1006 或远端传输失败（含超时） | 记录不可达，本地合成 + outbox 待重放 | 5 |

自动复用条件是一个整体：`quality=formal` 且 `status=active` 且 `shareable=true` 且完整 cache key 相等
且 SHA 校验通过且 ACL 允许，缺一项就不算命中。

### 17.6 退出码映射（沿用全平台跨契约口径）

| 码 | 含义 | TTS 库场景 | 任务侧动作 |
|---|---|---|---|
| 0 | OK | 命中取件、发布、校验、幂等发布成功 | 继续任务 |
| 1 | FAIL | SHA 不符、query-back 失败、损坏对象 | 隔离对象；重新合成后按新规格发布 |
| 2 | USAGE | 参数缺失、键字段不完整、缺 `--task-dir` | 补齐参数重跑，不降级 |
| 3 | NO_SOURCE | 未命中、资产不存在、`candidate` / `stale` 被拒绝 | 走 cache miss 合成；或按 §17.8 区别不可达 |
| 4 | FORBIDDEN | 敏感文本发布、ACL 越权、路径越界、只读库写入 | 停止发布，outbox 记原因，不绕过 |
| 5 | NETWORK | 1006 / 远端传输失败（含超时） | 按不可达处理，写 outbox 待重放 |
| 6 | NEEDS_ELEVATION | 需要提权 | 本轮不触发；出现即上报，不自行提权 |

### 17.7 正例 / 反例

正例（先查后合成，命中即复制）：

```text
任务需要一段中文旁白 → 生成完整 cache key（文本/音色/engine=lstts/model/参数/输出格式）
→ asset-tools tts-library lookup --spec spec.json → 命中 tts-1a2b3c4d5e6f7788
→ 校验 manifest + sha256 → fetch --dest assets/tts/original --task-dir .
→ 得到 assets/tts/original/tts-1a2b3c4d5e6f7788/<sha>.wav（复制，不硬链接）
→ 后续重采样写 work/audio/<name>.wav，并记 derived_from_asset_id=tts-1a2b3c4d5e6f7788
```

反例（跳过查库、直接对库原件加工）：

```text
任务需要一段中文旁白 → 直接调用 tts-runtime synth，不生成 cache key、不 lookup
→ 合成完成后没有 publish，公共库无新增，别的任务下次还要重合成
→ 或者把库里原件硬链接到任务目录并原地改采样率，导致库对象 SHA 变化
→ 两者都违规：前者违反 lookup_before_synth，后者违反 hardlink_forbidden 与「库原件不可变」
```

### 17.8 1006 不可达：只记不可达，不说「库里没有」

- `lookup` 返回 `unreachable=true`、退出码 3 时，计划与回执只能写「1006 不可达」，
  **禁止**写「库里没有」「无此类资产」——不可达不等于不存在。
- 任务继续：本地合成结果留在任务目录，发布请求写 `receipts/outbox/`（pending）。
- 恢复后按 `idempotency_key = sha256(asset_id|audio.sha256)` 幂等重放；重放前先清理同键 `_incoming` 残留。
- 无法记录不可达时按 `BLOCKED_TTS_LIBRARY_UNREACHABLE` 处理，不静默降级为「无库模式」。

### 17.9 平台字段与校验

`agent-profile.v1.json` 的 `default.tts_library` 是机器可读契约：根目录、索引、canonical 工具、lookup / fetch / publish 命令、
合成工具与引擎、复用条件、任务副本与派生目录、outbox、不可达动作、敏感默认与 GC 审批。
`verify-template.py` 的 `check_tts_library()` 会独立校验该段与本节标题、关键 token 是否一致；
模板与 profile 任一方改动，都必须同步另一方并重跑校验。

---

## 附录 A：字段速查

机器可读版本见同目录 `agent-profile.v1.json`。核心字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema` | string | 固定 `ark.agent-profile.v1` |
| `agent_name` | string | `方舟+角色`，不含任务名与时间戳 |
| `role` | enum | `coordinator` / `node-executor` / `hardware-bench` / `knowledge-curator` |
| `runtime.runtime_id` | string | 目标节点 |
| `runtime.model` | string | 工作区已注册模型 |
| `runtime.max_concurrent_tasks` | int | 见第 3 节，`hardware-bench` 固定 1 |
| `paths.task_root_windows` | string | `D:\zhsh\workspace\tasks`（常量） |
| `paths.task_root_linux` | string | `$HOME/workspace/tasks`（常量） |
| `paths.task_dir_pattern` | string | `<tasks-id>`（常量） |
| `paths.task_id_source` | string | issue 标识优先，否则唯一任务 ID |
| `paths.subdirs` | array | 固定五个子目录 |
| `paths.root_files` | array | 任务根下的 `plan.md`、`manifest.json` |
| `paths.on_violation` | string | 无法遵守目录规则时报 `BLOCKED_WORKDIR_POLICY` |
| `sources.git.canonical_repo` | string | 真源仓库 |
| `sources.git.ssh_alias` | string | SSH 别名（无凭据） |
| `sources.skillhub.manifest` | string | canonical 清单位置 |
| `storage.root` | string | 存储根 |
| `storage.quarantine` | string | 隔离目录 |
| `time.display_format` | string | `YYYY-MM-DD HH:MM:SS` |
| `time.locale_zone` | string | `Beijing`（固定 UTC+8） |
| `env_keys` | array | 只允许键名 |
| `supervision.rules` | array | 四条规则名 |
| `approval.requires` | array | 需审批的操作类别 |
| `execution_channel.mode` | string | 固定 `hidden-background` |
| `execution_channel.no_visible_terminal` | bool | Windows 必须 `true` |
| `execution_channel.non_interactive` | bool | 全平台必须 `true` |
| `execution_channel.forbidden_launchers` | array | 禁止的启动器与参数 |
| `execution_channel.unverifiable_action` | string | 证明不了通道时报 `BLOCKED_EXECUTION_CHANNEL` |
| `run_state.schema` | string | 事件流 schema，固定 `ark.run-state.v1` |
| `run_state.schema_ref` | string | 同目录 `run-state.v1.json` |
| `run_state.event_log` | string | `receipts/events/gates-<YYYYMMDD>.jsonl` |
| `run_state.stage_index` | string | `receipts/stage-index.json` |
| `run_state.events` | array | 五个门禁事件名 |
| `run_state.blocker_codes` | array | 五个 `BLOCKED_*` 码 |
| `run_state.preflight_checks` | array | `EXECUTION_CHECK.preflight.checks` 的固定 7 项 |
| `gate_events.watchdog_sample_seconds_min` / `_max` | integer | watchdog 采样区间 10–30 秒 |
| `execution_channel.launch_record` | string | 启动记录相对路径 `logs/launch.json` |
| `run_state.run_statuses` | array | run 状态全集 |
| `run_state.done_by` | string | 固定 `human-only` |
| `run_state.landing_status` | string | agent 交付后写 `in_review` |
| `stage_policy.id_source` | string | stage 来自 issue 整数字段 |
| `stage_policy.milestone` | string | 固定 `not-supported` |
| `stage_policy.barrier` | string | `--until-children-done --stage N` |
| `stage_policy.rollback` | string | 固定 `per-stage` |
| `stage_policy.delete_evidence` | string | 固定 `forbidden` |
| `gate_events.write_before_work` | bool | 开工前先写 `EXECUTION_CHECK` |
| `gate_events.progress_interval_minutes` | int | 固定 5 |
| `gate_events.missing_event` | string | 缺事件即置 `BLOCKED` |
| `gate_events.watchdog_channels` | array | 三通道：comment / run_record / artifact_mtime |
| `receipt_layers.formal` | string | 正式回执路径 |
| `receipt_layers.candidate` | string | 候选回执目录 |
| `receipt_layers.evidence_gap` | string | 证据缺口目录 |
| `receipt_layers.join_key` | string | 固定 `run_id` |
| `receipt_layers.reflow_source` | string | 固定 `formal-only` |
| `receipt_layers.schema_change` | string | 固定 `forbidden` |
| `kb_sync.enabled` | bool | 固定 `true`，知识同步必开 |
| `kb_sync.context_schema` | string | 查询留痕契约 `ark.kb-context.v1` |
| `kb_sync.delivery_schema` | string | 回流状态契约 `ark.delivery.v1` |
| `kb_sync.query_command` | string | `python3 <ark-kb>/tools/kb.py query --json` |
| `kb_sync.query_dims` | array | 五个查询维度 |
| `kb_sync.record_first` | bool | 固定 `false`，先查询后记录 |
| `kb_sync.refresh_points` | array | 四个刷新触发点 |
| `kb_sync.delivery_path` | string | `receipts/delivery.json` |
| `kb_sync.order` | array | 每个检查点的归档/入库顺序固定五步 |
| `kb_sync.query_back_top` | integer | 回流确认默认 top 20 |
| `kb_sync.no_kb_required_reasons` | array | 四类免回流原因 |
| `kb_sync.incomplete_code` | string | 缺状态位判 `DELIVERY_INCOMPLETE` |
| `kb_sync.layers.formal` | string | 正式回执路径 |
| `kb_sync.layers.candidate` | string | 候选回执目录 |
| `kb_sync.layers.evidence_gap` | string | 证据缺口目录 |
| `kb_sync.candidate_may_drive_dispatch` | bool | 固定 `false`，候选不驱动派发 |
| `kb_sync.checkpoint.event_schema` | string | 检查点契约 `ark.checkpoint.v1` |
| `kb_sync.checkpoint.wal` | string | 只追加 WAL `receipts/outbox/checkpoints-<YYYYMMDD>.jsonl` |
| `kb_sync.checkpoint.index` | string | outbox 状态索引 `receipts/outbox/outbox.json` |
| `kb_sync.checkpoint.append_only` | bool | 固定 `true`，永不改写、永不删除 |
| `kb_sync.checkpoint.idempotency_key` | string | `sha256(issue_id|run_id|stage|event_seq|evidence_digest)` |
| `kb_sync.triggers` | array | 12 个检查点触发器，顺序固定 |
| `kb_sync.final_receipt_role` | string | 固定 `aggregate-close-only`，只聚合不产知识 |
| `kb_sync.quality_tiers` | object | `formal` / `candidate` / `evidence_gap` 三层判据 |
| `kb_sync.failure_can_be_formal` | bool | 固定 `true`，失败可为 formal bug/method |
| `kb_sync.failure_outcome_forbidden` | string | 固定 `PASS`，失败知识不得写 PASS |
| `kb_sync.scopes` | array | 七级作用域，由近到远 |
| `kb_sync.scope_inherit` | string | 固定 `near-to-far` |
| `kb_sync.cross_scope_reference` | string | `derived_from` / `applies_to` / `exceptions` |
| `kb_sync.project_may_override_global` | bool | 固定 `false`，项目只加例外 |
| `kb_sync.promotion.min_projects` | integer | 提升门槛固定 2 个项目 |
| `kb_sync.promotion.promote_to` | array | 只允许 `capability` / `global` |
| `kb_sync.promotion.requires_review` | bool | 固定 `true`，提升需审核 |
| `kb_sync.promotion.demotion` | string | 降级用 `applies_to` / `exceptions`，不删除 |
| `kb_sync.outbox_close_when` | string | outbox 关闭三条件 |
| `kb_sync.recovery_scan` / `recovery_scan_when` | bool / string | run 启动时扫 WAL 补发 |
| `kb_sync.query_back_per_checkpoint` | bool | 固定 `true`，每个检查点单独 query-back |
| `tts_library.root` | string | `/srv/storage/ark/artifacts/audio/tts-library`（1006 公共库根，发布后只读） |
| `tts_library.index` | string | 可搜索索引 `index.json`，临时文件 + rename 原子重写 |
| `tts_library.canonical_tool` | string | 固定 `asset-tools`，库的唯一写入方 |
| `tts_library.lookup_command` | string | `asset-tools tts-library lookup --spec <spec.json>` |
| `tts_library.fetch_command` | string | `asset-tools tts-library fetch --spec <spec.json> --dest assets/tts/original --task-dir .` |
| `tts_library.publish_command` | string | `asset-tools tts-library publish --staging <dir> --task-dir .` |
| `tts_library.synth_tool` | string | 唯一合成入口 `tts-runtime`（只在 cache miss 时调用） |
| `tts_library.synth_engine` | string | 固定 `lstts`（云端 IndexTTS），不是独立 skill |
| `tts_library.lookup_before_synth` | bool | 固定 `true`，先查库再合成 |
| `tts_library.reuse_requires` | array | 六项复用条件：`quality=formal` / `status=active` / `shareable=true` / 完整 cache key / SHA 校验 / ACL |
| `tts_library.original_dir` | string | 库副本目录 `assets/tts/original`，只读、禁止原地加工 |
| `tts_library.derived_dir` | string | 派生处理落 `work/audio`（正式结果可写 `result/audio`） |
| `tts_library.hardlink_forbidden` | bool | 固定 `true`，取件只复制，禁止硬链接/符号链接/共享可写挂载 |
| `tts_library.derived_requires_asset_id` | bool | 固定 `true`，派生资产必须记 `derived_from_asset_id` |
| `tts_library.outbox_dir` | string | 发布失败与不可达重放写 `receipts/outbox` |
| `tts_library.unreachable_action` | string | 1006 不可达报 `BLOCKED_TTS_LIBRARY_UNREACHABLE`，不得说「库里没有」 |
| `tts_library.sensitive_default_shareable` | bool | 固定 `false`，敏感文本默认不共享 |
| `tts_library.gc_requires_approval` | bool | 固定 `true`，GC/配额/保留策略必须单独审批 |
| `compatibility.template_version` | string | 模板版本 |

---

*模板维护：改动本文件必须同步 `agent-profile.v1.json`、重跑 `tests/test_agent_template.py`、
用 `publish-template.py` 重新生成 manifest，并走 PR。禁止直接推 main。*
