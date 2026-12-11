# Server Command Runtime V1

## 调查与边界

Ops 基线为 `866a96d`。`tools/check.py` 执行离线回归，`tools/build_release.py` 打包 Git 跟踪文件并生成 SHA256。现有 world 模块面向游戏生命周期、诊断、脚本与策略，独立运行时没有复用游戏接口或游戏执行身份。

主体查阅版本为 `2b7cd68a`。`tools/mlog_mcp_http_profiles.py` 的 `dispatch` 接受已解析的 profile 和 principal，负责逐次 ACL、限流和工具列表过滤。`tools/mlog_acl.py` 的工具授权支持通配符，静态 OAuth 路径允许 Runner。因此必须给 Ops 设置显式授权分支，两个过滤路径均需经过它。

本地部署文档和运维手册记录 `mlogent-mcp.service`、`mlogent-dp-mcp.service`、`mlogent-world.service`。配置例保留独立服务身份和连接组，待部署审查确认实际身份、发行版、systemd 版本、工具路径及 journal 可见范围。没有连接 ECS，也没有核对当前活动单元、effective UID、文件授权或 cgroup。

## 本机通信

Unix stream socket。每个连接接受一条 UTF-8 JSON 行（含换行最多 8192 字节），回复一条 JSON 行后关闭。连接 UID 必须匹配服务配置中的 gateway UID，错误 UID 直接关闭。协议合法且已接收的请求返回 `{"v":1,"ok":true,"result":{...}}` 或 `{"v":1,"ok":false,"error":"code"}`。网关应限制回复为 64 KiB。根对象和参数对象均拒绝未知字段或重复键。

所有请求共用必填 `v: 1`、`op`、`subject`、`scope: "ops:diagnostics"`。subject 是服务端配置的稳定主体标识。MCP 输入 Schema 的对象均须设置 `additionalProperties: false`，以下字段全部必填。网关构造公共信封。

| MCP tool / op | 输入 | 成功结果 |
| --- | --- | --- |
| ops_capabilities | 空对象 | actions、max_timeout、result_retention_seconds、request_deduplication_seconds、degraded、accepting_tasks |
| ops_exec | action、args、timeout、request_id | 等待完成后返回任务状态 |
| ops_start | 同 ops_exec | 返回任务状态，可轮询 |
| ops_status | task_id | 返回任务状态 |
| ops_read | task_id、stream、cursor、limit | data、next_cursor、eof、truncated、untrusted |
| ops_cancel | task_id | 请求结束进程组并返回最终状态 |
| ops_list | 空对象 | 当前主体任务状态列表 |

action 为 `uptime`、`cpu`、`memory`、`disk`、`processes`、`network`、`service_status` 或 `service_logs`。args 为对象，前六个动作传空对象，后两项传 `{"unit":"example.service"}`，精确匹配配置；服务日志只读最新 100 行。timeout 为整数 1–30 秒。request_id 为 1–128 个 ASCII 字母、数字、下划线、冒号、@、点或连字符。task_id 是 32 位十六进制字符串。stream 为 stdout 或 stderr。cursor 为 0–32768 的整数，按净化后文本的 Unicode 码点计数，limit 为 1–4096 的整数。调用方从 cursor=0 开始按 next_cursor 翻页。输出发布于终态，运行中返回空页、eof=false。每路最多保留 32 KiB 原始前缀，输出经替换与 UTF-8 解码后仍有限额。

任务状态包含 task_id、action、state、created_at（UTC Unix 秒）、exit_code 和两路 truncated。state 为 running、exited、timed_out、cancelled、launch_failed 或 cleanup_failed。exited 中 exit_code 可以是非零，Linux 信号退出为负数。其余状态返回 null。cleanup_failed 表示运行时不能安全确认进程及管道已清理完成，包括进程组 leader 已退出但后代仍持有管道，或一秒清理期限内无法确认进程退出。出现该状态会锁存运行时 degraded，拒绝新的 ops_exec 和 ops_start，并在 capabilities 返回 degraded=true、accepting_tasks=false。授权主体仍可查询 capabilities、list、status、read，以及取消其他尚在运行的任务；终态任务的重复 cancel 返回现有状态。锁存仅在进程重启时清除。运维人员须先停止服务、确认 systemd cgroup 已无任务，再显式启动服务恢复执行。cancel 和自然退出同时完成时已完成的进程优先。配置最多容纳 64 个主体，每个状态或日志动作最多配置 64 个不同服务单元，因此 capabilities 响应小于 20 KiB。全局最多 4 个任务同时运行，每主体最多 2 个。完成结果保留 5 分钟，最多全局 128 个、每主体 32 个，超限时先淘汰该主体最早结果。request_id 的去重记录保留 15 分钟，最多全局 256 条、每主体最多 64 条，且每主体的实际上限按配置主体数平均分配。到达去重上限时请求拒绝为 capacity，不淘汰仍在承诺窗口内的重放记录。

错误码包括 invalid_request、unsupported_version、forbidden、invalid_arguments、action_denied、request_conflict、result_expired、capacity、degraded、task_not_found、invalid_cursor、unavailable。跨主体与未知任务统一返回 task_not_found。相同主体在 15 分钟窗口内使用同一 request_id 和相同动作、参数及时限时返回原任务；参数不同返回 request_conflict。若结果在 5 分钟保留期结束或容量淘汰后重放，返回 result_expired，绝不重复启动命令。窗口过期后 request_id 可以再次使用。网关将协议拒绝和连接故障映射成 MCP isError，合法任务结果保留 state 与 exit_code。运行时进入 degraded 后 capabilities 可查询，ops_exec 和 ops_start 返回 degraded，其他已授权的任务查询与取消仍可调用。运行时离线时禁用 Ops 工具发现，直接调用按授权状态返回拒绝或 unavailable，不触发其他服务。连接读取有 2 秒上限，exec/cancel 的响应超时需要覆盖 1 秒清理时间，适配器应限制并发并避开主体的共享请求线程。

## 威胁模型

* 调用者可掌握其他任务 ID、尝试命令注入或冒充运维主体。进程 UID 信任只授予网关。网关每次重新验证 OAuth 授权并从验证后的 issuer + subject 导出稳定、唯一且符合配置格式的 ID。运行时每次要求 ops scope 和本机 subject 清单。共享 MCP UID 下的全部进程属于该信任边界。
* 平台管理员维护 root 所有且运行时不可修改的二进制、单元和策略配置。动作是源代码审查过的固定可执行路径及参数模板，配置决定主体授权动作和精确服务清单。添加命令需代码评审。固定 cwd、独立环境、关闭 stdin，无 shell。后续写操作需另行设计，并绑定主体、动作、规范化参数、目标和有效期及原子消费的一次性审批。
* 同一主体的 request_id 及动作、argv、时限指纹保留 15 分钟，内存中最多 256 条、每主体最多 64 条，实际主体上限按不超过 64 个已配置主体平均分配。满额时拒绝新请求，不提前淘汰仍有效的重放记录。任务结果保留 5 分钟，内存中最多 128 条、每主体 32 条；结果被淘汰后重放返回 result_expired，15 分钟窗口内不会重复启动命令。两类记录在运行时重启后均清空，因此调用方遇到重启期间的不确定结果应报告状态未知。普通取消和超时只在进程组 leader 仍存活时发送 SIGKILL；若 leader 已退出但管道仍未关闭，运行时避免向可能已复用的数字 PGID 发信号，报告 cleanup_failed 并锁存 degraded，禁止所有新执行。进程组清理和管道等待最多 1 秒，终态任务的重复取消只返回现有状态，不再发送信号。其他运行中任务仍可查看与取消。服务退出最多等待运行任务 5 秒，之后 systemd 按 KillMode=control-group 清理该单元 cgroup。显式恢复前需要确认服务 cgroup 已空。Linux 不保证可立即中断处于不可中断内核等待的进程。进程组策略不覆盖主动脱离进程组的程序，systemd cgroup 是服务退出边界；新增命令仍须审查派生进程行为。
* 单元日志和诊断输出可能包含攻击内容。MCP 应将其放进结构化数据字段，保留 untrusted 标记并禁止据此自动触发其他工具。归档不含任务输出、原始参数或凭据。保留文本用模式遮盖常见凭据，任意格式的秘密无法保证命中。默认日志清单为空，只有数据分级和日志源审核通过后才开放专用服务日志。禁止向服务账户授予宿主机全量 journal 读权限。
* 审计写入 journald，包括逐次授权决策、配置内主体、操作、启动动作、任务 ID 和终态。由宿主 journald 执行保留与配额，单元配置写入速率上限，洪泛时可丢弃。网关仍须保存登录和拒绝事件。服务单元使用 ProtectSystem=strict、PrivateTmp、PrivateDevices 和 AF_UNIX/AF_NETLINK 限制。诊断命令仅读取 /proc、/sys 和挂载表，依赖标准输入输出与 /dev/null。systemctl 状态查询依赖本机 systemd Unix socket。设备、用户主目录、临时目录、内核设置和网络族的可见性受限。日志动作仍默认未授权，因为运维账户没有授予通用 journal 组权限。系统级资源额度由 unit 提供。

## 主体配套改动

在 OAuth access token 的签发、校验和撤销路径增加单独的运维授权。Reader、Runner 通配符、静态密码与玩家身份均不能隐式扩大授权。把已经验证的授权上下文传到 HTTP dispatcher，增加显式 Ops 路由、Schema 注册、工具列表过滤、工具调用鉴权以及带超时的 UDS 客户端。现有 dispatcher 的 principal 参数不能自行证明 OAuth scope。MCP 应在身份校验成功后才联系运行时。配套改动需独立评审，并用真实 MCP 客户端验证授权 list/call、普通账户拒绝及服务停用时既有工具工作。

## 安装与回滚

1. 校验发布包 SHA256。Linux 上创建专用非 root 账户和专用网关组，仅加入明确授权的 MCP 服务账户。运行时账户以该组作为主组。使用 root 持有的 `/opt/mlogent-ops-runtime/venv` 安装目录和 Python 3.10+ venv，安装发布包。v1 helper 会按该固定路径校验 Runtime 解释器、模块和祖先目录；不要改写 unit 的运行路径或把代码目录交给 Runtime 用户写入。
2. 从示例安装 root 持有的 `/etc/mlogent/server-runtime.json`，权限 0640，组为网关组。填写实际 MCP UID、主体验证后派生的 ID 和最小动作清单。配置文件不得含凭据。首次验收只启用 uptime/free/df 和经核准的服务状态。日志默认关闭。
3. 在隔离 Linux 上用 `systemd-analyze verify` 检查安装后的 unit。安装后执行 `systemctl daemon-reload`，授权环境可显式 `systemctl start mlogent-server-runtime`，按需 enable。核对 socket 为 0660 且目录为 0750，核对 cgroup 限制、journal 能力、跨 UID 拒绝。升级替换到新的 root 所有版本目录并重启单一运维单元。
4. 停用执行 `systemctl disable --now mlogent-server-runtime`，cgroup 和运行目录随服务清理。卸载移除对应 unit、策略与安装版本，执行 daemon-reload。回滚使用先前校验过的版本和匹配配置，或保持服务关闭。MCP 集成开关独立关闭，游戏单位无需操作。

## systemd 239 / cgroup v1 memory+swap 兼容

systemd 239 may ignore newer `ProtectKernelLogs=` and `ProtectClock=` settings. The Runtime unit therefore also masks `/dev/kmsg` and `/proc/kmsg` with `InaccessiblePaths=`; the Linux systemd integration test checks those paths from the running service's mount namespace. `ProtectClock=` has no equivalent enforced by this unit on systemd 239, so that kernel-clock protection remains a documented residual difference. The Runtime still runs as a dedicated non-root UID with an empty capability set and `NoNewPrivileges=yes`.

目标 ECS 使用 systemd 239 与 cgroup v1。该环境中的 `MemoryMax=128M` 已实测映射到 `memory.limit_in_bytes=134217728`，但 `MemorySwapMax=` 不会设置 v1 `memory.memsw.limit_in_bytes`。因此，v1 主机需要在 Runtime 接受请求前设置总 memory+swap 上限 `150994944` 字节（144 MiB）。这项总量限制不等同于 cgroup v2 的独立 swap 上限。

`deploy/mlogent-server-runtime-cgroup-v1.conf` 是只为 systemd 239 / v1 主机安装的 service drop-in；它调用 root-owned helper：

```ini
ExecStartPre=+/usr/bin/python3 -I /usr/libexec/mlogent-ops-cgroup-v1-memsw.py
```

`+` 只用于这个固定的短时 pre-start helper。helper 不接受参数，执行前检查 EUID 为 root、自身为不可由 group/other 写入的 root-owned 普通文件；并逐项检查 helper、helper 解释器、Runtime venv 解释器、venv 中的 Runtime 模块、策略配置、systemd unit、v1 drop-in 以及它们全部祖先目录均由 root 控制且没有 group/other 写权限。Runtime 的 Python 版本从 root 控制的 `pyvenv.cfg` 读取，应用导入目录也逐一核验。helper 还验证 unit 和 drop-in 使用固定的 Runtime 和 helper 路径。从 `/proc/self/cgroup` 验证目标是唯一固定服务 `/system.slice/mlogent-server-runtime.service`，并确认 helper PID 确实位于该 cgroup。v1 分支只操作 `/sys/fs/cgroup/memory/system.slice/mlogent-server-runtime.service`，验证 systemd 已先应用 `memory.limit_in_bytes=134217728`，随后设置并回读 `memory.memsw.limit_in_bytes=150994944`。任何缺项、路径不匹配、物理限额不匹配、权限或回读错误都会令 `ExecStartPre` 非零退出，阻止 Runtime 启动。脚本没有通用 unit/path/value/command 参数，也不会调用 shell 或 systemctl。

候选安装方式（当前仅供评审，未在 ECS 安装）：

```sh
install -o root -g root -m 0644 deploy/mlogent-ops-cgroup-v1-memsw.py \
  /usr/libexec/mlogent-ops-cgroup-v1-memsw.py
install -d -o root -g root -m 0755 \
  /etc/systemd/system/mlogent-server-runtime.service.d
install -o root -g root -m 0644 deploy/mlogent-server-runtime-cgroup-v1.conf \
  /etc/systemd/system/mlogent-server-runtime.service.d/20-cgroup-v1-memsw.conf
systemd-analyze verify /etc/systemd/system/mlogent-server-runtime.service
namei -l /usr/bin/python3 /usr/libexec/mlogent-ops-cgroup-v1-memsw.py \
  /etc/systemd/system/mlogent-server-runtime.service \
  /etc/systemd/system/mlogent-server-runtime.service.d/20-cgroup-v1-memsw.conf \
  /opt/mlogent-ops-runtime/venv/bin/python \
  /opt/mlogent-ops-runtime/venv/lib/python3.12/site-packages/mlogent_ops/server_runtime.py
runuser -u mlogent-ops-runtime -- test ! -w /usr/libexec/mlogent-ops-cgroup-v1-memsw.py
runuser -u mlogent-ops-runtime -- test ! -w /opt/mlogent-ops-runtime/venv/lib/python3.12/site-packages/mlogent_ops/server_runtime.py
```

helper 的发布副本、解释器、Runtime venv/导入模块、策略配置、unit、drop-in 及所有祖先目录必须由 root 持有；除 root 外不可写。安装时用 `namei -l` 审查整条路径，并以 Runtime 用户执行 `test ! -w` 检查特权文件和代码；若主机使用 ACL，也要确认没有额外写授权。helper 在每次启动前重复核验这些路径和固定的 ExecStart 配置。Runtime 继续使用 unit 中的非 root `User=`、`NoNewPrivileges=yes`、空能力集与 `ProtectControlGroups=yes`，自身不能更改 cgroup。`ExecStartPre=+` 的短时 root 边界需与 helper 及 systemd drop-in 一并评审；不得把 helper 改成通用特权管理器。

该 drop-in 为 v1 专用。现代 cgroup v2 部署不安装此 drop-in，沿用当前 service unit 的 `MemoryMax=128M`，不增加或更改 `MemorySwapMax`，因而不改变现有 v2 swap 行为。若维护者选择在 v2 主机保留 drop-in，helper 会严格验证相同的 service cgroup 与 `memory.max=134217728`，随后不写任何 cgroup 文件；未验证到现有 memory 上限则失败关闭。

### ECS 受控验证证据与范围

Phase 1.5 的 ECS 实验使用了 `/run` 下临时 unit `codex-ops-phase15-memsw.service`、临时固定 helper 和 UDS readiness probe。`systemd-analyze verify` 通过；pre-start 中确认 memory limit 为 `134217728` 并将 memsw 设置/回读为 `150994944`；Runtime readiness 报告 EUID `65534` 且 cgroup 写入被拒绝。`daemon-reload` 后值未变化；stop/restart 重新应用限制；SIGKILL 异常退出后停止并清理该临时 cgroup。移除 `ExecStartPre=+` 的负向对照写入失败、unit 启动失败且没有 MainPID/socket。实验前后生产 MCP、DP、World 的 PID、活动状态及 memory 限额不变；临时 unit 与 helper 随后清理。

随后在相同目标 ECS 上，又将**本 PR 新增的 helper 源码原样复制到 `/run`**，用 `/run/systemd/system/mlogent-server-runtime.service` 临时单元验证（预检确认正式 unit 为 `not-found`；该单元只运行睡眠探针，不启动 Ops Runtime）。`systemd-analyze verify` 通过；helper 的 root 身份、安装文件属性、固定 cgroup 路径、helper PID membership 及 memory limit 检查均通过；实际写入并回读 memsw 值。非 root 探针 EUID 为 65534，看到两个限额正确，尝试打开 memsw 控制文件写入被 `PermissionError` 拒绝。测试期间 `daemon-reload` 不覆盖 memsw；restart 和 SIGKILL 异常退出后的重启都重新应用限额。移除 `ExecStartPre=+` 的负向对照在 ExecStart 前失败（MainPID=0、无 readiness marker）；恢复后重新启动通过。

验证前后主 MCP、DP MCP 和 World 的 PID、活动状态和各自 memory/memsw 值相同。测试不产生负载、不修改全局 Swap。临时服务停止后精确移除 `/run` 下的 unit/helper/probe 并 daemon-reload；最终正式 unit 为 `not-found`、测试 cgroup 和运行目录均不存在。systemd journal 中的临时单元记录由 journald 按正常保留策略轮转。正式安装前仍须以管理员批准的维护变更部署 helper 与 v1 drop-in；本次没有安装正式 unit/drop-in，也没有启用 Ops Runtime。cgroup v2 部署不应因此启用 v1 drop-in。

## 验证记录

初始回归在 Ops main 与分支上均复现 PolyAI 测试失败。main 新增了两类建筑事件监听器，旧测试把所有事件当作世界加载。测试夹具现在分别校验世界加载及两个建筑事件的注册幂等性，未修改游戏代码。Ubuntu 工作流执行真实诊断命令、任务上限和重放淘汰、异常脱离进程组的限时清理与 degraded 锁存、终态重复取消与正常退出不发送进程组信号、畸形与超大 UDS 帧，以及强制要求成功的 systemd 安装、命令语义、权限和停用测试。systemd 测试还将一个受控的脱离会话子进程放入临时服务 cgroup，停用后检查该 cgroup 为空。配置上限测试保证 capabilities 响应大小有界。真实 MCP 客户端及生产验收仍需后续授权环境审查。
