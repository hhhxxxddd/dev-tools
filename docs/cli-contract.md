# CLI 与自动化接口约定

[English](cli-contract.en.md) · [配置与运行](usage.md) · [项目声明](project-config.md)

本约定从 0.5.0 起适用。公共接口是命令、退出码和 JSON 输出；Python 模块、worker 入口及本机状态文件不是供第三方调用的 API。

## 自动构建和实例标识

`build NAME --pause|--resume --json` 保留 `action=build`，返回布尔字段 `build_paused`。该字段也出现在 `status` 和项目列表的状态项中。恢复操作成功表示监控已获准继续，最新改动是否生效需查询 `status`。

启用安全热重启或就绪文件时，运行中的服务项含不透明字符串 `instance` 和 `generation`。重新启动会更换实例标识，同一份运行副本保留代次。若新版本启动失败且已恢复旧版本，`recovery.rollback.<服务名>` 包含 `failed_generation` 和 `restored_generation`。应分别检查服务的 `ready` 和项目的 `recovery`。旧版本可能可用，同时最新构建仍待处理。

## 原因摘要与诊断

项目状态和列表项新增 `summary`（字符串或 null）、`diagnostics`（最多 32 条事实）。诊断包含稳定 `code`、`stage`、`severity=error|warning|info`、可选 `service` 和白名单 `evidence`（如 `http_status/exit_code/check`）；不包含完整原始日志、响应正文、环境变量或未过滤的异常参数；异常线索的 message 为限长、脱敏后的异常首句。`summary` 按调用端语言生成，自动化应判断错误码。`start/prepare/restart/build` 的错误文档也增加这两个字段，不改变退出码或原有 `error` 字段。

evidence 还可包含脱敏 target、整数 errno、exception/command，以及 Compose 的 container/state/health。log.message 为关联到失败尝试的异常线索，log.tail 为发生时间未确认的日志尾部线索，两者不作为已确认根因。服务项的 log_diagnostics 与项目诊断共享相同事实结构。status 的文本与操作失败文本也显示这些线索，不增加原始日志正文。

状态新增 `desired_running`（布尔或 null）、`expected_workers` 和 `recovery_progress`（对象或 null）。恢复进度含 `state=waiting|running|failed|unknown`、`stage/service/task/attempt/last_progress_at/retry_in_seconds`；旧 worker 缺少的值为 null。时间为 Unix 秒，倒计时仅用于展示；查询不写入状态。服务项可含 `diagnostics/updated_at/last_failure/restart_count`。健康、就绪和可选服务的既有聚合语义不变。

项目 `status` 与 `list` 条目增加 `state`，其中 `unexpected-stop` 表示仍期望运行但必需服务均已停止，`monitor-down` 表示服务运行时缺少必需监控，`unprepared` 表示初次准备尚未完成。`updating` 和 `recovering` 表示最近 120 秒有首次准备或构建进度、重试进度，等待重试、失败或进度不明显示 `recovery-pending`。自动化仍以 `ready` 和诊断为准。`last_started_at`、`last_failure_at` 为已记录的最近启动成功和失败时间，单位为 Unix 秒，无记录时为 null，旧端可能省略。已选服务全部移除时，`selection_empty=true`、`ready=false`，诊断为 `selection.empty`。

`restart [项目名] [--service 服务名]` 保持当前端默认值和原有退出码。Windows 查询 WSL 列表时，任一地址族成功后，`windows_access.checks[].skipped_families` 记录跳过或取消的地址族（`ipv4` 或 `ipv6`），未跳过时为空数组。`attempts` 仅包含已完成的探测。详细状态仍检查两个地址族。

## 命令与输出

环境参数 `-e win|wsl` 可放在命令前后，显式参数始终指定执行端。具名 `start` 和 `stop` 省略 `-e` 时，分别只读查询 Windows 和配置的 WSL 发行版的注册表。仅一端注册时在该端执行。两端同名或任一查询无法确认时以退出码 `1` 停止，并提示指定 `-e`。两端均无匹配时报告项目未注册。查询只检查注册，具名启停的实际执行超时规则保持不变。

其他命令、`start --all` 和省略项目名的启停默认使用当前平台。省略项目名时，当前目录必须唯一匹配选定环境中注册的源码或工作目录。跨端读取目标侧配置，不传递调用端 `--config`。Windows hosts 的实际操作仅支持 win。`list --all` 不能与显式环境参数同时使用。

工具箱命令 `dev-tools ssh|hosts|ports|which|net` 单独执行时显示对应帮助，等同于加 `-h` 或 `--help`，成功退出 0；显式 `-e` 查询目标端帮助。此行为由命令目录统一决定，具体子命令的必需参数仍会校验。

`--json` 只选择输出格式。`scan` 只读扫描；`check` 只读检查完整准备计划；`init` 创建缺少的配置；`prepare`、`start` 执行准备。没有公开的 `--dry-run`。

`check --json` 的 `stale_builds` 是需要结构构建的服务名数组，可能为空；`tasks` 包含计划执行的任务。旧状态没有构建指纹时也会列入。`ready` 表示计划没有未解决的问题，并不表示 `stale_builds` 为空或服务已启动。

支持 JSON 的命令在 stdout 输出一个 UTF-8 JSON 对象，过程日志与第三方输出使用 stderr。分别捕获两条流，不要解析 `2>&1` 的合并输出。跨平台调用也验证目标返回单个 JSON 对象；持续日志跟踪与长时间准备、启停和构建操作，无论文本或 JSON 输出，均不使用列表查询的 30 秒超时。

`logs [项目名] [服务名]` 的单个位置参数始终为项目名，省略服务时汇总并加 `[服务名]` 标识，指定服务时输出原始日志。省略项目名筛选服务使用 `logs --service 服务名`；`--task` 可汇总或筛选任务，位置服务参数与 `--service` 互斥。logs 没有 JSON 模式；`--` 后的参数不作为控制器选项解释。`config edit --json`、`self update --json`、`self upgrade --json` 和 `ssh edit/connect --json` 是参数错误。语言仅由本机配置选择，默认中文；键名、错误代码、状态枚举和数字不随语言变化。说明、描述、诊断文字和第三方输出不适合机器匹配。

## 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 查询或执行完成；不表示所有服务已就绪，也不表示没有可升级软件 |
| `1` | 运行失败、配置无效、扫描/初始化/准备检查被阻塞，或查询仅得到部分结果 |
| `2` | 用法或参数错误，包括未知命令、非法环境、无效参数组合 |
| `130` | 用户中断 |

`scan`、`init`、`check` 有未解决项时返回 `1`。`status` 查询成功返回 `0`，即使 `ready=false`。`list --all` 的环境查询失败时保留其他结果并返回 `1`；单个项目状态中的 `error` 不表示注册列表查询失败。查询到缺失状态（例如 `self status` 的 WSL 未部署）也可成功返回 `0`。

`ssh connect` 是原生客户端入口，保留客户端或会话的退出码（例如 7 或连接失败的 255），Ctrl+C 映射为 130；其原始输出不包装为 JSON。

`report` 保留完整报告。采集器明确记录 `failed`、`timeout`、`partial`、`parse-error`，存在 `discovery_issues`，或仓库明确记录 fetch 失败、`worktree=error`、`tracking=tracking-error` 时返回 `1`。可选工具 `missing`、禁用项 `skipped`、正常发现更新 `updates` 本身不使退出码非零。

## 格式版本

| 接口 | 当前版本 | 说明 |
|---|---|---|
| 项目 JSON 与统一错误文档 | `schema_version=3` | 公共 CLI 格式版本，与程序发行版本分别演进 |
| 本机注册 JSON | `schema_version=3` | 绑定存储格式版本；不因 CLI 版本变化自动升级或失效 |
| `dev-tools.toml` | `schema=1` | 项目声明格式，必须为整数 `1` |
| `self status` 成功 JSON | `schema_version=1` | 所选目标的部署状态，独立于项目 JSON 协议 |
| 本机 `config.toml` | 无版本字段 | 严格校验已知字段、类型和范围 |

程序版本由 `dev-tools --version` 输出。内部 worker、准备指纹、恢复进度与缓存记录不保证供外部编辑或长期解析。本轮未改变注册存储数值，也不迁移注册。

成功的 `config`、`sysinfo`、`report` 保留各自既有 JSON 形状，不强加项目协议的 `schema_version`。`self status` 改为独立的 `schema_version=1`，不再使用旧的 controller_version/wsl 结构。根据调用的命令解析字段。未知字段可忽略；不要依赖键顺序、缩进、未承诺的数组顺序或人类文案。新增字段允许扩展；删除字段、改变类型或既有语义须明确更新格式版本及本约定。

## 主要结果字段

项目 JSON 的 `environment` 使用 `windows|wsl`；`list --all` 顶层为 `all`，每个项目保留自己的环境。CLI 的 `win` 不改变 JSON 中既有的 `windows` 标识。本机路径为对应平台的原生路径。

| 命令 | 可依赖的主要字段和语义 |
|---|---|
| `scan` | `action=scan`；`tools` 为工具名到版本证据的对象；`conflicts/unresolved/diagnostics` 为数组 |
| `init` | `action` 保留 mise 配置处理结果，如 `created/preserved/unresolved`；`project_config.action/path` 单独描述项目配置，不把顶层 action 改成 `init` |
| `check` | `action=check`；布尔 `ready` 表示计划没有未解决项；`unresolved/tasks/resolution_tasks` 为数组；不表示已经安装或启动 |
| `prepare/start/stop/restart/build/unregister/rename` | 成功包含对应 `action`、`name`、`completed=true`；rename 的 name 为新注册名 |
| `register/show` | 包含 `binding`；show 另含共享声明 `project` |
| `status` | 布尔 `prepared/ready`；布尔或 null 的 `healthy`；对象 `services/workers`；诊断值或 null 的 `recovery/maintenance_error` |
| `list` | 数组 `projects` 包括状态或单项目错误记录；`--all` 另有布尔 `complete` 和数组 `errors` |

`scan/init/check` 另含 `scope` 对象：`scopes` 为 `{path,reasons}` 数组，reason 使用 `root/workflow/workspace/discovery/scan.roots` 标识；`files` 为项目内元数据路径数组，`truncated` 为达到兜底深度限制而未进入的目录。路径相对源码根，分隔符为 `/`。`check.warnings` 是诊断文案数组，深度截断通过警告和 `scope.truncated` 表达，不单独令 ready=false。扫描规则不读取 `.gitignore`；各端使用同一规则并应用目标平台工作流覆盖。

`status.ready` 包含准备指纹有效、服务就绪、监控运行和无待恢复操作等条件。`healthy=null` 表示至少一个必需服务健康状态未知；否则当前聚合值与项目就绪状态一致。单项探测应读取 `services.<name>.health`，值为 `healthy|unhealthy|unknown`。服务 `phase` 为 `starting|running|restarting|stopped|failed`；`pid/exit_code` 可以为 null。恢复与错误详情用于诊断，不应依赖其人类模板文本。

WSL 状态新增 `health_scope=wsl-local` 和 `access_targets`。Windows 查询 WSL 的 list/status 时，`health_scope=windows-to-wsl`，访问失败或未检查也是未就绪条件；原始值保留为 `runtime_ready/runtime_healthy`。`windows_access.state` 为 `reachable|unreachable|unknown|not-applicable`，`checks` 含 service、target、reachable、可选 peer/http_status 或 stage/code，以及 IPv4/IPv6 的 attempts。旧端缺少有效访问信息时 unknown 对应 `ready=false, healthy=null`。服务级 phase/health 始终描述 WSL 运行状态，停止的服务不进行 Windows 访问探测。

Windows 侧 HTTP 访问探测使用 `GET`，仅读取响应头并关闭连接；保留超时限制，不跟随重定向或使用代理。仅支持 `GET` 的健康接口不会因不支持 `HEAD` 被误判；5xx 响应仍表示访问失败。通用 `net check` 继续使用 `HEAD`。

辅助命令主要字段：config 有 `path/state/settings/origins/errors`，state 为 `loaded|missing|invalid`；sysinfo 有 `system/config_state/sections/directories/tools/commands`；report 有 `collected_at/platform/repositories/discovery_issues/collectors`；self status 有 `schema_version=1/environment/controller_version/deployment`，environment 为 `windows|wsl`，deployment 有 `state/version`，已安装时包含目标原生 `path`，WSL 另有 `distro`。部署 state 为 `installed|missing|unavailable`，不可用或缺失时 controller_version 为 null；该状态查询仍返回 0。

服务状态新增布尔 required，表示当前启动选择内必须就绪的服务及其依赖；缺少该字段时按 true 处理。可选客户端关闭不阻塞项目 ready/healthy，也不使 list 显示“部分运行”；status 保留其 stopped/failed 状态及“可选”标记。Windows-to-WSL 访问聚合只由必需服务的检查决定，可选服务的访问结果仍保留在 checks 中。显式 start 遇到可选服务启动失败返回 1，共享服务与监控继续运行，不创建项目级恢复阻塞。

health.json 为 HTTP 响应字段子集，要求字段类型和值匹配，允许额外字段，最多读取 64 KiB；不跟随重定向或使用代理。scan/init/check 的 scope.reasons 另支持 tauri，表示已纳入前端的 src-tauri 元数据。

## 工具箱结果

`ssh list --edit` 和 `hosts list --edit` 是交互式写入入口，不能与 `--json` 同用；普通 list 仍只读。交互按键不属于机器接口；未确认保存不写配置。SSH 主机新增 `field_sources`：hostname/user/port/proxy 对应 `{source,line}` 或 null（内建默认值），与别名声明的 source/line 分开。

`ssh list [关键词] --json` 使用 `schema_version=3`、`action=ssh`、`operation=list` 和 `environment=windows|wsl`，省略环境时仅查当前端。结果含 `hosts/files/warnings` 数组和布尔 `complete`。主机字段为 `name/hostname/user/port/proxy_jump/proxy_command/source/line/unresolved_fields/conditional`；端口为整数或 null，`proxy_command` 为布尔或 null，`conditional` 为布尔。无法静态确定的字段为 null，并在 `unresolved_fields` 中列出（`hostname|user|port|proxy`）。`source/line` 指向别名声明；`warnings` 项有稳定的 `code/source/line`。完整读取返回 0，部分读取保留结果并返回 1；条件配置本身不视为读取失败。

`ssh show <别名> --json` 使用相同的 schema_version/action/environment，operation 为 show，以单个 host 对象替代 hosts 数组，另保留 files/warnings/complete；host 字段与 list 相同。show 仅做静态读取，不执行 ssh -G 或 Match exec。edit 使用声明原文件和目标侧编辑器，connect 调用目标原生 SSH；两者均不支持 JSON，缺少相应目标命令会在操作前明确报错。

`hosts` 的 JSON 使用 `schema_version=3`、`action=hosts`、`operation=list|profiles|backups|use|off|restore`、`environment=windows` 和原生 `path`。`list` 提供 `entries/profile/invalid_lines/conflicts/complete`；每个条目有 `address/names/enabled/comment/line/profile`，冲突有 `domain/version/addresses/lines`。`profiles` 提供 `profiles` 数组，每项有 `name/path/entries/status`，状态为 `active|inactive|modified|invalid`。`backups` 提供备份记录数组（`id/before/after/operation/can_restore`），校验值为 SHA-256。写入操作提供布尔 `changed`、字符串或 null 的 `backup`、布尔或 null 的 `dns_flushed`。`hosts edit --json` 为参数错误。所有查询只读；写入校验失败退出 1，冲突或不完整的条目仍可在清单结果中检查。

`ports`、`which`、`net` 均使用 `schema_version=3`、对应 `action`、`environment=windows|wsl`、布尔 `complete` 与字符串警告代码数组 `warnings`；支持两端原生执行与 `-e` 双向调用。旧目标端不支持时返回 `target_command_unsupported`，不自动部署。

`ports list|show PORT --json` 提供 `operation/port/protocol/entries`；list 的 port 为 null，protocol 为 `all|tcp|udp`。条目含 `protocol/family/address/port/pid/process/executable/projects`，family 为 `ipv4|ipv6`；pid、process、executable 可为 null，projects 为 `{project,service}` 数组。查询为空仍完整成功；部分读取返回 1。

`which COMMAND --json` 提供 `command/scope/found/candidates`，scope 固定 `path`。候选含 `path/resolved/origin/selected`，resolved 可为 null；仅第一项 selected=true。origin 为静态来源标记，例如 `mise|mise-shim|scoop|scoop-shim|venv|windows-app-alias|path`。不承诺 shell 或动态 shim 的最终执行目标。未找到或读取不完整返回 1。

`net info --json` 提供 `hostname/dns_servers/proxies/proxy_scope/wsl_networking_mode/wsl_configuration`，proxy_scope 固定 `environment`；实际模式无法确定时为 null，Windows 声明另存于 wsl_configuration。代理项有 `variable/valid`，有效时另有 `scheme/host/port/credentials`；port 可为 null，credentials 为布尔，绝不输出用户名或密码。

`net check TARGET --json` 提供 `target/host/port/connection_mode/timeout/proxies/stages/healthy`，connection_mode 固定 `direct`，target 不含 URL 查询参数。stages 为已执行阶段的顺序前缀（`dns/tcp/tls/http`，按协议取舍），各项含 `stage/status/code/duration_ms`，status 为 `ok|failed`；成功 DNS 可含 addresses，TCP 可含 peer，TLS 可含 version，HTTP 可含 http_status。失败后不再执行后续阶段；完整诊断与目标健康分开，探测失败时 complete=true、healthy=false、退出 1。阶段代码为 `ok|timeout|certificate_invalid|connection_refused|probe_failed|http_status`。

## 错误文档

明确请求 JSON 的运行错误、参数错误以及解析前的配置错误输出以下形状；无法识别命令时 `action` 为 null，否则为顶层命令名（例如 `self`）。`message` 是本地化的安全说明，不序列化完整命令参数、原始异常或异常中的 stdout/stderr。

```json
{
  "schema_version": 3,
  "action": "status",
  "error": {
    "code": "project_not_registered",
    "message": "项目未注册；请先执行 dev-tools register",
    "details": {}
  }
}
```

| error.code | 含义 | 可选 details |
|---|---|---|
| `invalid_arguments` | 命令用法或参数无效 | 无 |
| `invalid_config` | 本机或已识别的 TOML 配置无效 | 无 |
| `project_not_registered` | 指定项目未注册，或当前目录没有匹配注册 | 无 |
| `project_environment_ambiguous` | 具名启停省略 `-e` 时，两端均注册同名项目 | 无 |
| `project_environment_unconfirmed` | 具名启停省略 `-e` 时，无法完成注册查询 | 无 |
| `timeout` | 子进程、只读查询或服务就绪等待超时 | 数字 `timeout_seconds`（已知时） |
| `preparation_failed` | prepare/start 项目操作失败 | 整数 `returncode`（已知时） |
| `operation_failed` | 其他运行错误或目标环境未返回有效 JSON | 整数 `returncode`（已知时） |
| `target_unavailable` | 目标控制器缺失或连接检查失败 | `environment/controller_version/target_version/returncode`（已知时） |
| `target_version_mismatch` | 目标执行约定不兼容 | `environment/controller_version/target_version/returncode`（已知时） |
| `target_command_unsupported` | 目标版本不支持命令或参数 | `environment/controller_version/target_version/returncode`（已知时） |
| `target_response_invalid` | 目标 JSON 或协议不符合约定 | `environment/controller_version/target_version/returncode`（已知时） |
| `interrupted` | 用户中断 | 无 |

`details` 始终为对象，没有可公开的安全事实时为 `{}`。脚本应按 code 分支，不解析 message。原始第三方过程日志仍可能出现在 stderr，应作为日志处理。

Windows 跨端探测失败时，`target_unavailable` 的 details 可增加 `reason`：`powershell_missing`（未找到 PowerShell 7）、`interop_unavailable`（WSL 无法启动 Windows 程序）、`probe_timeout`（版本探测超时）、`entrypoint_invalid`（入口解析失败）或 `entrypoint_failed`（入口探测失败，包含 returncode）。人类输出保留具体原因，不把 root/sudo 的 PATH 缺失统一误报成部署缺失。

扫描/初始化/检查阻塞及列表/报告部分结果保留各自诊断 payload，不强行改成错误文档。无效配置的 `config --json` / `config check --json` 保留配置字段并增加 `schema_version/action/error`。非零退出码不意味着只有 error；按命令检查错误字段、`ready`、`complete` 或采集状态。

源码仓库中的 `tests/test_cli_contract.py` 集中验证接口约定，执行行为与只读边界另有功能测试覆盖。

`list` 默认只查当前环境；显式 `-e` 只查目标端，只有 `list --all` 汇总两侧。列表项目新增整数数组 `ports` 与字符串数组 `types`，来自显式健康检查、根 mise 和任务/服务工具声明；未知时为空数组，人类表格显示 `-`。

`start --all` 只操作当前或指定环境，不接受项目名或 `--service`。JSON 包含 `projects` 和布尔 `complete`，每项有 `name/status`（`started|skipped|failed`）；单项失败继续处理其余项目，整体退出 `1`。已有活动 worker 的项目跳过，不重新准备或启动。
