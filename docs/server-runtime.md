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

1. 校验发布包 SHA256。Linux 上创建专用非 root 账户和专用网关组，仅加入明确授权的 MCP 服务账户。运行时账户以该组作为主组。使用 root 持有的版本目录和 Python 3.10+ venv，安装发布包，确保模块在 venv 站点目录内。单元中的 venv 路径可通过安装副本调整。
2. 从示例安装 root 持有的 `/etc/mlogent/server-runtime.json`，权限 0640，组为网关组。填写实际 MCP UID、主体验证后派生的 ID 和最小动作清单。配置文件不得含凭据。首次验收只启用 uptime/free/df 和经核准的服务状态。日志默认关闭。
3. 在隔离 Linux 上用 `systemd-analyze verify` 检查安装后的 unit。安装后执行 `systemctl daemon-reload`，授权环境可显式 `systemctl start mlogent-server-runtime`，按需 enable。核对 socket 为 0660 且目录为 0750，核对 cgroup 限制、journal 能力、跨 UID 拒绝。升级替换到新的 root 所有版本目录并重启单一运维单元。
4. 停用执行 `systemctl disable --now mlogent-server-runtime`，cgroup 和运行目录随服务清理。卸载移除对应 unit、策略与安装版本，执行 daemon-reload。回滚使用先前校验过的版本和匹配配置，或保持服务关闭。MCP 集成开关独立关闭，游戏单位无需操作。

## 验证记录

初始回归在 Ops main 与分支上均复现 PolyAI 测试失败。main 新增了两类建筑事件监听器，旧测试把所有事件当作世界加载。测试夹具现在分别校验世界加载及两个建筑事件的注册幂等性，未修改游戏代码。Ubuntu 工作流执行真实诊断命令、任务上限和重放淘汰、异常脱离进程组的限时清理与 degraded 锁存、终态重复取消与正常退出不发送进程组信号、畸形与超大 UDS 帧，以及强制要求成功的 systemd 安装、命令语义、权限和停用测试。systemd 测试还将一个受控的脱离会话子进程放入临时服务 cgroup，停用后检查该 cgroup 为空。配置上限测试保证 capabilities 响应大小有界。真实 MCP 客户端及生产验收仍需后续授权环境审查。
