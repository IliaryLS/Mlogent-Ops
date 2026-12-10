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
| ops_capabilities | 空对象 | actions、max_timeout、retention_seconds |
| ops_exec | action、args、timeout、request_id | 等待完成后返回任务状态 |
| ops_start | 同 ops_exec | 返回任务状态，可轮询 |
| ops_status | task_id | 返回任务状态 |
| ops_read | task_id、stream、cursor、limit | data、next_cursor、eof、truncated、untrusted |
| ops_cancel | task_id | 请求结束进程组并返回最终状态 |
| ops_list | 空对象 | 当前主体任务状态列表 |

action 为 `uptime`、`cpu`、`memory`、`disk`、`processes`、`network`、`service_status` 或 `service_logs`。args 为对象，前六个动作传空对象，后两项传 `{"unit":"example.service"}`，精确匹配配置；服务日志只读最新 100 行。timeout 为整数 1–30 秒。request_id 为 1–128 个 ASCII 字母、数字、下划线、冒号、@、点或连字符。task_id 是 32 位十六进制字符串。stream 为 stdout 或 stderr。cursor 为 0–32768 的整数，按净化后文本的 Unicode 码点计数，limit 为 1–4096 的整数。调用方从 cursor=0 开始按 next_cursor 翻页。输出发布于终态，运行中返回空页、eof=false。每路最多保留 32 KiB 原始前缀，输出经替换与 UTF-8 解码后仍有限额。

任务状态包含 task_id、action、state、created_at（UTC Unix 秒）、exit_code 和两路 truncated。state 为 running、exited、timed_out、cancelled 或 launch_failed。exited 中 exit_code 可以是非零，Linux 信号退出为负数。其余状态返回 null。cancel 和自然退出同时完成时已完成的进程优先。任务遵循全局 4 并行、主体 2 并行、总计 128 个保留任务的上限。

错误码包括 invalid_request、unsupported_version、forbidden、invalid_arguments、action_denied、request_conflict、capacity、task_not_found、invalid_cursor、unavailable。跨主体与未知任务统一返回 task_not_found。网关将协议拒绝和连接故障映射成 MCP isError，合法任务结果保留 state 与 exit_code。运行时离线时禁用 Ops 工具发现，直接调用按授权状态返回拒绝或 unavailable，不触发其他服务。连接读取应有独立上限，exec/cancel 的响应超时需要覆盖清理时间，适配器应限制并发并避开主体的共享请求线程。

## 威胁模型

* 调用者可掌握其他任务 ID、尝试命令注入或冒充运维主体。进程 UID 信任只授予网关。网关每次重新验证 OAuth 授权并从验证后的 issuer + subject 导出稳定、唯一且符合配置格式的 ID。运行时每次要求 ops scope 和本机 subject 清单。共享 MCP UID 下的全部进程属于该信任边界。
* 平台管理员维护 root 所有且运行时不可修改的二进制、单元和策略配置。动作是源代码审查过的固定可执行路径及参数模板，配置决定主体授权动作和精确服务清单。添加命令需代码评审。固定 cwd、独立环境、关闭 stdin，无 shell。后续写操作需另行设计，并绑定主体、动作、规范化参数、目标和有效期及原子消费的一次性审批。
* 相同主体的 request_id 在完成后保留 15 分钟，期间同一动作、参数和超时复用任务，变参请求拒绝。记录位于内存，重启丢失，当前仅允许只读诊断。客户端遇到跨重启的不确定结果应报告状态未知。运行时进程结束后 systemd 清理服务 cgroup，正常超时和取消清理进程组。脱离进程组的程序依赖服务 cgroup 兜底，新增命令仍须验证子进程行为。
* 单元日志和诊断输出可能包含攻击内容。MCP 应将其放进结构化数据字段，保留 untrusted 标记并禁止据此自动触发其他工具。归档不含任务输出、原始参数或凭据。保留文本用模式遮盖常见凭据，任意格式的秘密无法保证命中。默认日志清单为空，只有数据分级和日志源审核通过后才开放专用服务日志。禁止向服务账户授予宿主机全量 journal 读权限。
* 审计写入 journald，包括逐次授权决策、配置内主体、操作、启动动作、任务 ID 和终态。由宿主 journald 执行保留与配额，单元配置写入速率上限，洪泛时可丢弃。网关仍须保存登录和拒绝事件。时间、输出及迟滞内存有界，系统级资源额度由 unit 提供。

## 主体配套改动

在 OAuth access token 的签发、校验和撤销路径增加单独的运维授权。Reader、Runner 通配符、静态密码与玩家身份均不能隐式扩大授权。把已经验证的授权上下文传到 HTTP dispatcher，增加显式 Ops 路由、Schema 注册、工具列表过滤、工具调用鉴权以及带超时的 UDS 客户端。现有 dispatcher 的 principal 参数不能自行证明 OAuth scope。MCP 应在身份校验成功后才联系运行时。配套改动需独立评审，并用真实 MCP 客户端验证授权 list/call、普通账户拒绝及服务停用时既有工具工作。

## 安装与回滚

1. 校验发布包 SHA256。Linux 上创建专用非 root 账户和专用网关组，仅加入明确授权的 MCP 服务账户。运行时账户以该组作为主组。使用 root 持有的版本目录和 Python 3.10+ venv，安装发布包，确保模块在 venv 站点目录内。单元中的 venv 路径可通过安装副本调整。
2. 从示例安装 root 持有的 `/etc/mlogent/server-runtime.json`，权限 0640，组为网关组。填写实际 MCP UID、主体验证后派生的 ID 和最小动作清单。配置文件不得含凭据。首次验收只启用 uptime/free/df 和经核准的服务状态。日志默认关闭。
3. 在隔离 Linux 上用 `systemd-analyze verify` 检查安装后的 unit。安装后执行 `systemctl daemon-reload`，授权环境可显式 `systemctl start mlogent-server-runtime`，按需 enable。核对 socket 为 0660 且目录为 0750，核对 cgroup 限制、journal 能力、跨 UID 拒绝。升级替换到新的 root 所有版本目录并重启单一运维单元。
4. 停用执行 `systemctl disable --now mlogent-server-runtime`，cgroup 和运行目录随服务清理。卸载移除对应 unit、策略与安装版本，执行 daemon-reload。回滚使用先前校验过的版本和匹配配置，或保持服务关闭。MCP 集成开关独立关闭，游戏单位无需操作。

## 验证记录

Windows Python 3.11 的新增参数策略测试通过，Linux 专用用例按平台跳过。完整回归发现 `run_poly_verification_tests.py` 的 `test_following_challenge_pass_failure_limits_and_cleanup` 断言 3 != 1，未修改的 Ops main 上复现。Linux 工作流覆盖真实进程与 UDS；systemd 沙箱和真实 MCP 客户端验收另行执行。
