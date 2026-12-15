# XBridge CLI 与 JSON 契约（schema_version 1）

人类可读输出和机器输出来自同一数据结构。机器模式（`--json`、`--jsonl`）下，stdout 只输出约定的 JSON，诊断信息写到 stderr。状态与派送规则见 [design.md](design.md)。

## 通用约定

| 项 | 规则 |
|---|---|
| 调用端身份 | `--client-id` 或 `$XBRIDGE_CLIENT_ID`，默认 `local-user`。请求去重、`status --request-id` 和控制权都按此身份划分。每个 Agent 会话应设置自己的身份 |
| 请求 ID | `submit`、`cancel` 的 `--request-id` 由调用方生成并自行保存；省略时 CLI 会生成一个（非 JSON 模式下打印到 stderr）。同 ID 同内容返回原记录；内容有任何变化返回 `request_conflict` |
| 任务正文 | 优先用 `--prompt-file PATH`（`-` 表示 stdin），避免正文出现在进程参数里 |
| 状态目录 | `--home` 或 `$XBRIDGE_HOME`，默认 `~/.xbridge` |
| 服务 | `submit`、`cancel`、`doctor --handshake` 会按需启动服务；`status`、`result`、`watch` 在服务未运行时只读 SQLite，且不会启动服务。连接 Socket 被拒（调用端在沙箱里）时返回 `service_unavailable`，不会再拉起服务；`doctor` 的 `service.running` 此时为 `null`，并附 `error` |

## 命令

### doctor

```sh
xbridge doctor [ENGINE] [--profile P] [--handshake | --plan submit|resume|desktop|steer|fork|handoff] [--json]
```

默认只检查路径、`--version`、服务状态、存储状态和已记录的握手结果，不启动引擎，不创建会话。`--handshake` 会启动引擎一次，只发送 `initialize`，然后关闭，并把能力摘要写入 `connections.handshake`。

每个引擎报告发现路径、版本、上次握手、`operations` 和最近一次打开会话时记录的 `last_session`。模型列表缺失时为 null。`--plan` 预览适配器路径，实际模型和原生接口能力在派送时核对。

`doctor codex --plan desktop --json` 用当前档案的 Codex CLI 在临时目录导出实验协议，不启动服务，不创建或修改对话。读取 `engines.codex.desktop` 判断能力，退出码 0 表示检查已完成。

| `status` | 含义 |
|---|---|
| `compatible` | CLI 声明了入队和历史核对所需的方法与关键字段。检查 `controls.edit`、`controls.promote`、`controls.withdraw` 判断可选操作 |
| `incompatible` | 核心方法或字段缺失，详见 `missing`。阻止新消息入队 |
| `unavailable` | 未找到 CLI 或导出失败，详见 `reason`。阻止标准 CLI 的新消息入队 |
| `unverified` | 自定义 stdio 启动器没有统一的导出命令，`source=runtime_only`。提交前检查实际线程、队列及历史响应 |

`active_turn=native_client` 表示由原生客户端控制正在执行的桌面轮次。预检不验证客户端是否已打开某个线程或是否暂停了队列。提交回执表示服务已受理，查看 `status JOB` 中的 `delivery`、`error` 和 `next` 确认实际派送情况。

### submit

```sh
xbridge submit ENGINE (--cwd DIR | --resume JOB_OR_SESSION | --native-session ID --cwd DIR | --fork JOB | --handoff JOB --cwd DIR)
               [--route auto|direct|desktop] [--model MODEL_ID]
               [--prompt-file F | --prompt TEXT] [--request-id R] [--profile P] [--access full|read-only]
               [--take-control --expect-epoch N] [--accept-unverified-isolation] [--json]
```

| 选项 | 含义 |
|---|---|
| `--cwd` | 新会话的工作区，按 realpath 规范化并保存 |
| `--resume` | 在某个任务（`job_…`）或会话（`ses_…`）所在的会话上继续。引擎、档案、工作区必须一致，否则返回 `binding_mismatch` |
| `--native-session` | 目标原生会话 ID，必须提供匹配的工作区。首次指定 Codex 持久线程且允许 full 时，默认交给原生队列 |
| `--route` | auto 默认新会话直接运行，已交给桌面的任务续聊时沿用原生队列。直接管理的 Codex 线程在恢复时报 active writer 时，允许 full 且未固定模型才可转入原生队列。direct 限定直接执行，desktop 限定已有 Codex 线程 |
| `--model` | 新会话或交接可指定精确模型 ID。Codex 分页查询 model/list 并核对线程回报，AGY 对照会话提供的模型列表选取。已选模型随直接会话绑定 |
| `--fork` | 从已完成任务创建独立原生分支，保留引擎、档案、访问级别和工作区。Codex 截止到目标轮，AGY 仅从会话当前末端分支 |
| `--handoff` | 在目标工作区新建会话，将完整可见结果作为 JSON 参考数据附在新任务正文前。保存来源任务 ID，拒绝未完成或结果不全的任务 |
| `--take-control --expect-epoch N` | 当前控制代次为 N 时原子取得控制权 |
| `--access` | `full`（默认）：引擎按完整权限运行，工具权限请求由 XBridge 自动批准一次；`read-only`：写入被阻断。续接时必须与会话一致，否则 `binding_mismatch` |
| `--accept-unverified-isolation` | 仅对 `read-only`：允许对 `isolation_verified: false` 的档案提交 |

回执示例（任务已可靠受理，尚未派送）：

```json
{
  "schema_version": 1, "ok": true, "request_id": "req-1", "job_id": "job_…", "session_id": "ses_…",
  "engine": "agy", "state": "queued", "delivery": "not_sent", "hold": null, "attempt_id": null,
  "native_session_id": null, "native_turn_id": null, "last_seq": 1,
  "controller": {"id": "client-a", "epoch": 1}, "session_frozen": null, "next": null, "replayed": false
}
```

`replayed: true` 表示本次是重复请求，返回的是原任务的当前状态；如果原任务因服务重启处于 `hold`，重复请求会释放它。

### 控制原任务

```sh
xbridge submit ENGINE (--steer JOB [--expect-turn TURN] | --edit JOB) --prompt-file F --request-id R --json
xbridge submit ENGINE (--promote JOB | --release JOB | --reconcile JOB) --request-id R --json
```

每项独立操作使用独立的请求 ID。相同请求重放原控制回执，不重复写入。可用 `--take-control --expect-epoch N` 显式接手。控制只作用于指定任务所在的 XBridge 会话。

| 动作 | 回执与边界 |
|---|---|
| `--steer` | 直接执行的活动任务。Codex 校验当前轮，接纳后返回 steered。AGY 的 written 表示已写入，需等待原任务结算。等待权限或用户回答时暂停插话 |
| `--edit` | 仅替换等待中的任务正文。已入原生队列时核对消息身份和原文。交接任务若需改写，撤回后重新交接 |
| `--promote` | 提到所在队列的队首。原生队列提交全量 ID 排列，不改变其余消息的相对顺序。遇到并发修改或回执不明时需重新核对 |
| `--release` | 释放空闲的受管会话。桌面观察连接只解除本地绑定。活动工作、未决状态或本地排队会阻止释放 |
| `--reconcile` | 有客户端消息 ID 的 Codex 未知任务，重新核对原生队列与历史。没有重新提交。用 status / result 读取后续结果 |

`effect=unknown` 返回退出码 8。不要自动换请求 ID 重新发送，也不要把插话改成排队。桌面原生队列沿用原线程的模型和权限。每个会话最多交出一条未结算的 XBridge 任务，后续任务保留在本地队列。

### status

```sh
xbridge status [JOB_ID | --request-id R] [--all] [--limit N] [--json]
```

返回任务视图：`state`、`delivery`、`cancel`、`hold`、`attempt_id`、`native_session_id`、`native_turn_id`、`business_inputs`（XBridge 写出业务输入的次数）、`result`（`pending` | `complete` | `partial` | `missing`）、`controller`、`session_frozen`、`connection`（`live` | `lost` | `idle_attached` | `none` | `unknown`）、`observers`、`last_seq`、`last_native_at`（最后一次原生证据的时间）、`service.running`、`error`、`next`。不带参数时列出本调用端最近的任务。

新增 `route`、`branch`、`parent_job`、`client_message_id`、`queued_submission_id`、`queue_order` 和 `steer_writes`。本地 queue_order 只决定尚未交出的任务顺序。`business_inputs` 统计原任务的派送意图次数，不能据此确定原生执行次数。`steer_writes` 单独计数。桌面连接显示 observer。`native_queued` 表示原生入队，`running` 表示已关联到轮次，`reconciling` 表示重启或手工核对中。

### watch

```sh
xbridge watch JOB_ID [--after SEQ] [--jsonl] [--no-follow] [--timeout S]
```

每行输出一个 JSON 对象。

```jsonl
{"type": "watch", "job_id": "…", "after": 0, "last_seq": 12, "state": "running", "follow": true, "observer_id": "obs_…"}
{"type": "event", "delivery": "backlog", "event": {"job_id": "…", "seq": 1, "attempt_id": null, "kind": "job.accepted", "source": "service", "ts": "…", "data": {}}}
{"type": "event", "delivery": "live", "event": {"seq": 13, "kind": "message.delta", "source": "live", "data": {"text": "…"}}}
{"type": "notice", "code": "storage_failure", "message": "…"}
{"type": "end", "reason": "terminal", "last_seq": 20, "state": "completed"}
```

`end.reason`：`terminal`（退出码 0）、`unknown`（8）、`no_follow` / `service_not_running` / `timeout` / `connection_closed`（10）。写入停滞的观察者会被服务直接断开（客户端看到 `connection_closed`），可从最后确认的 `seq` 重连。游标大于 `last_seq` 时返回 `cursor_ahead`；早于可用范围时返回 `event_gap`，并在 `details` 中给出可用范围。

### result

```sh
xbridge result JOB_ID [--attempt A] [--json]
```

```json
{
  "schema_version": 1, "ok": true, "job_id": "…", "attempt_id": "…", "state": "completed", "final": true,
  "delivery": "acknowledged", "cancel": "none", "business_inputs": 1,
  "native_status": "completed", "stop_reason": "end_turn", "text": "…",
  "tools": [{"id": "…", "title": "…", "kind": "read", "status": "completed"}],
  "permissions": [{"key": "…", "kind": "permission", "outcome": "cancel", "by": "cancel"}],
  "completeness": "complete", "evidence": {"source": "live", "connection_id": "…", "native_session_id": "…",
  "native_turn_id": null, "rpc_id": 3, "first_progress_seq": 8, "business_inputs": 1},
  "gaps": [], "error": null
}
```

`text`：ACP 为本轮全部可见消息片段的拼接；Codex 为本轮最后一条 `agentMessage`。`gaps` 的可能取值：`tool_calls_unfinished`、`final_text_missing`、`empty_reply`、`permission_refused_during_turn`、`late_activity_after_stop`、`delivery_unknown`、`outcome_unknown`、`service_restarted`、`abandoned_unknown`、`not_sent`、`cancelled_before_dispatch`、`rejected_by_engine`。`result` 只是执行回执，用户目标是否达成要由指挥端另行核对。

### cancel

```sh
xbridge cancel JOB_ID [--request-id R] [--attempt A] [--take-control --expect-epoch N] [--json]
```

回执中的 `effect`：

| effect | 场景 |
|---|---|
| `withdrawn` | 未派送的任务，原子撤回 |
| `requested` | 运行中的任务，已记录取消请求，等待原生终态确认（随后 `cancel` 变为 `sent` → `confirmed` / `too_late` / `unconfirmed`） |
| `unconfirmed` | 已经观察到原生客户端在执行该轮，XBridge 没有发出中断。`ok=false`，退出码 8，按 `native_session_id`、`native_turn_id` 和 `next` 到原生客户端处理 |
| `already_requested` | 已有取消在途，不会再发原生取消 |
| `abandoned` | `delivery_unknown` / `outcome_unknown` 的任务，操作者放弃并解除会话冻结 |
| `acknowledged` | 已终态但因迟到的原生活动冻结了会话，确认后解冻 |
| `none` | 已终态，无动作 |

桌面等待中的输入按队列 ID 定向删除，成功后为 `cancel=withdrawn`。若已消费，返回未确认或实际完成状态，需在原生客户端停止活动轮。放弃未知任务仅解除 XBridge 冻结，不能撤回原生客户端可能已接收的输入。

### service（管理命令）

`xbridge service run`（前台运行）、`xbridge service start`（后台启动）、`xbridge service stop [--force] [--json]`（等服务完全退出后返回，`--json` 回执带 `stopped`）。有运行中或排队中的任务时，`stop` 返回 `session_busy`；`--force` 会让运行中的任务进入未知状态。

## 错误与退出码

错误对象：`{"code", "message", "stage", "retryable", "next", "ids", "details"}`，机器模式下包在 `{"schema_version": 1, "ok": false, "error": {…}}` 里。

| 退出码 | 错误码 |
|---:|---|
| 0 | 成功 |
| 1 | `internal_error` |
| 2 | `invalid_argument`（含 argparse 用法错误） |
| 3 | `service_unavailable`、`storage_failure` |
| 4 | `request_conflict`、`session_busy`、`stale_controller`、`not_controller`、`wrong_target`、`binding_mismatch`、`permission_denied`、`isolation_unverified` |
| 5 | `not_found` |
| 6 | `event_gap`、`cursor_ahead`、`slow_consumer` |
| 7 | `engine_unavailable`、`engine_protocol_error`、`auth_required`、`resume_failed` |
| 8 | `result` / `watch` 遇到 `delivery_unknown` 或 `outcome_unknown`，控制回执为 `unknown`，或 `cancel` 直接返回 `unconfirmed` |
| 10 | `result` 的任务尚未结束；`watch` 未到终态就结束 |

## 事件类型

| 类别 | kind |
|---|---|
| 任务 | `job.accepted` `job.opening` `job.held` `job.released` `job.completed` `job.failed` `job.cancelled` `job.rejected` `job.abandoned` `job.delivery_unknown` `job.outcome_unknown` |
| 投递 | `attempt.created` `delivery.intent` `delivery.written` `delivery.acknowledged` `attempt.quiet` |
| 引擎与会话 | `engine.attached` `engine.waiting_capacity` `session.opened` `session.reused` `session.open_unknown` `session.frozen` `session.unfrozen` |
| 控制与观察 | `control.transferred` `observer.attached` `observer.detached` |
| 取消 | `cancel.requested` `cancel.sent` `cancel.deferred` `cancel.unconfirmed` `cancel.rejected` `cancel.native_error` |
| 原生内容（ACP） | `message.delta` `thought` `tool.call` `tool.update` `plan` `native.user_echo` `native.notice` |
| 原生内容（Codex） | `native.turn_started` `native.turn_id` `message.delta` `item.started` `item.completed` `plan` `native.status` `native.error` `native.foreign_turn` |
| 反向请求 | `permission.requested` `permission.resolved` `permission.auto_allowed` `permission.auto_rejected` `native.request_unsupported` |
| 历史与补录 | `history.user` `history.agent` `history.thought` `history.tool_call` `history.tool_update` `history.plan` `history.notice`（`source: replay`）、`result.reconciled`（`source: reconcile`） |
| 异常 | `native.late_activity` `native.noise` |

## 配置

`$XBRIDGE_HOME/config.json` 按深合并覆盖默认值：

```json
{
  "engines": {
    "agy":   {"command": ["agy", "acp"], "process_mode": "per_session", "isolation_verified": false,
              "baseline_version": "1.5.31", "session": {"mode": "default"},
              "args_by_access": {"read-only": ["--sandbox"]}, "env": {}, "profiles": {}},
    "codex": {"command": ["codex", "app-server"], "process_mode": "per_session", "isolation_verified": false,
              "baseline_version": "0.177.1", "thread": {"approvalPolicy": "never"},
              "sandbox_by_access": {"full": "danger-full-access", "read-only": "read-only"},
              "env": {}, "profiles": {}}
  },
  "policy":   {"permission": "hold", "permission_timeout_s": 300},
  "timeouts": {"initialize_s": 30, "open_session_s": 120, "cancel_confirm_s": 30, "close_s": 5,
               "settle_s": 30, "quiet_warn_s": 600, "acp_next_prompt_guard_s": 0.5,
               "queue_poll_s": 2, "queue_missing_s": 30, "control_s": 15},
  "idle":     {"session_release_s": 300, "codex_release_s": 30, "service_exit_s": 900},
  "limits":   {"observer_queue": 2000, "observer_stall_s": 30, "prompt_bytes": 1048576,
               "line_bytes": 67108864, "tool_content_chars": 4000,
               "max_engine_processes": 4},
  "service_env_passthrough": []
}
```

- `idle.codex_release_s` 限定 Codex 空闲保留时间，取它与通用 `session_release_s` 的较小值。通用值设为 0 时关闭定时释放。
- `queue_poll_s` 是观察间隔。只有队列和历史都找不到目标消息才开始计算 `queue_missing_s`，等待超时后保留未知状态。已在队列里的消息不因等待时间长而自动重发。
- `engines.<name>.profiles.<profile>`：与引擎配置深合并，通过 `--profile` 选择。
- `engines.<name>.args_by_access`：按访问级别追加到启动命令的参数。AGY 默认 `read-only` 追加 `--sandbox`（不带它时 AGY 不为写入发权限请求）。
- `engines.agy.session.mode`：默认 `default`（AGY 1.5.30 在该模式下对写文件和终端命令发权限请求）。新建或恢复 ACP 会话后用 `session/set_mode` 切换到该模式；引擎未提供该模式时任务失败，不会发送任务。设为 `null` 则沿用引擎自己的默认模式。
- 前台服务、自动拉起的服务以及 `doctor` 启动引擎命令时，只继承固定环境变量（`HOME`、`PATH`、`USER`、`LANG` 等）和 `service_env_passthrough` 中列出的变量。后者作用于所有引擎，仅填写需要共享的变量名。档案的 `engines.<name>.env` 可以单独覆盖或删除变量，值为 `null` 时删除。
- 旧配置的 `limits.stderr_tail_bytes` 不再生效。握手失败时仅保留错误码与 stderr 字节数等诊断信息。已存在的状态库记录保持原样。
- `version_command`：可选，完整的版本检查命令，替代 `[command[0], *version_args]`。
- AGY 方案 A：`"command": ["agy", "acp", "--process-per-session"], "process_mode": "shared"`；方案 B：`"command": ["agy", "acp"], "process_mode": "per_session"`（默认）。
