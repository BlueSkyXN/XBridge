# XBridge CLI 与 JSON 契约（schema_version 1）

人类可读输出和机器输出来自同一数据结构。机器模式（`--json`、`--jsonl`）下，stdout 只输出约定的 JSON，诊断信息写到 stderr。状态与派送规则见 [design.md](design.md)。

## 通用约定

主控端 A 通过 CLI 调用服务。Claude Code 和 Codex 的插件都使用这个入口。`doctor` 和 `submit` 中的 `ENGINE` 指被控端 B，内置名称为 `codex`（Codex App Server）和 `agy`（Antigravity CLI 的 ACP 接口）。`xbridge doctor --json` 的 `engines` 列出当前配置的引擎。`claude` 和 `zcode` 均非内置目标。

| 项 | 规则 |
|---|---|
| 调用端身份 | `--client-id` 或 `$XBRIDGE_CLIENT_ID`，默认 `local-user`。请求去重、`status --request-id` 和控制权都按此身份划分。每个 Agent 会话应设置自己的身份 |
| 请求 ID | `submit`、`cancel` 的 `--request-id` 由调用方生成并自行保存；省略时 CLI 会生成一个（非 JSON 模式下打印到 stderr）。同 ID 同内容返回原记录；内容有任何变化返回 `request_conflict` |
| 任务正文 | `--prompt-file PATH`（`-` 表示 stdin）与 `--prompt TEXT` 二选一。优先用文件或标准输入，避免正文出现在进程参数里 |
| 状态目录 | `--home` 或 `$XBRIDGE_HOME`，默认 `~/.xbridge` |
| 服务 | `submit`、`cancel`、`doctor --handshake` 会按需启动服务。`status`、`result`、`wait`、`watch` 在服务未运行时只读 SQLite。若仍有任务需要核对，运行 `xbridge service start` 后再查原任务 ID。调用端没有 Socket 连接权限时，这四个查询返回 `service_unavailable`（退出码 3），`doctor` 的 `service.running` 为 `null`，并附 `error` |

## 命令

### doctor

```sh
xbridge doctor [ENGINE] [--profile P] [--handshake | --plan submit|resume|desktop|steer|respond|fork|handoff] [--json]
```

默认检查路径、运行版本查询并读取服务、存储和已有握手记录，不创建原生会话。`--handshake` 会启动引擎一次，完成初始化后关闭，并把能力摘要写入 `connections.handshake`。

每个引擎报告发现路径、版本、上次握手、`operations` 和最近一次打开会话时记录的 `last_session`。模型列表缺失时为 null。`--plan` 预览适配器路径，实际模型和原生接口能力在派送时核对。

`doctor agy --plan submit --json` 在 `engines.agy.access_flags` 下分别列出当前档案的文件配置 `configured` 和运行中服务已加载的配置 `service`。每份按 `full` 和 `read-only` 返回 `sandbox`、`skip_permissions` 两个布尔值，只表示启动参数中检测到的开关，不包含完整命令，也不能证明实际隔离效果。服务未启动、无法连接或无法报告该档案时，`service` 为 null，结合顶层 `service.running` 和引擎的 `gaps` 判断。两份配置不同时，先等现有任务结束，再重启服务并复查。

`doctor codex --plan desktop --json` 用当前档案的 Codex CLI 在临时目录导出实验协议，不启动服务，不创建或修改对话。读取 `engines.codex.desktop` 判断能力，退出码 0 表示检查已完成。`status` 描述协议兼容性。另看 `profile_requires_direct`，为 true 时档案固定了模型或思考强度，即使协议兼容也不能通过桌面队列发送。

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
| `--cwd` | 新会话的工作区，按 realpath 规范化并保存。显式指定 `--resume`、`--native-session`、`--fork` 或 `--handoff` 时，空字符串或纯空白 ID 返回 `invalid_argument`，不会按工作区新建任务 |
| `--resume` | 在某个任务（`job_…`）或会话（`ses_…`）所在的会话上继续。引擎、档案、工作区和访问级别必须一致，否则返回 `binding_mismatch` |
| `--profile` | 默认 `default`。Codex 直接执行可用内置 `questions` 档案。两者共享原生线程，已绑定线程须使用原档案，换档案重新指定 `--native-session` 会返回 `binding_mismatch`。自定义同名档案优先 |
| `--native-session` | 目标原生会话 ID，必须提供匹配的工作区。首次指定 Codex 持久线程且允许 full 时，未固定模型或思考强度的档案默认走原生队列 |
| `--route` | auto 默认新会话直接运行。已交给桌面的任务续聊时沿用原生队列。直接管理的 Codex 线程在恢复时报 active writer 时，允许 full 且未固定模型和思考强度才可转入队列。direct 限定直接执行，desktop 限定已有 Codex 线程。已固定模型或强度时显式选择 desktop 会返回 `binding_mismatch` |
| `--model` | 新会话或交接可指定目标引擎的精确模型 ID，省略时沿用目标端设置。Codex 分页查询 model/list 并核对线程回报，AGY 对照会话提供的模型列表选取。已选模型随直接会话绑定。XBridge 没有通用的思考强度参数 |
| `--fork` | 从已完成任务创建独立原生分支，保留引擎、档案、访问级别和工作区。Codex 截止到目标轮，AGY 仅从会话当前末端分支 |
| `--handoff` | 在目标工作区新建会话，将完整可见结果作为 JSON 参考数据附在新任务正文前。受理时和写入前都核对来源。若排队期间来源降级，目标任务为 `rejected / not_sent`，错误码 `wrong_target` |
| `--take-control --expect-epoch N` | 当前控制代次为 N 时原子取得控制权 |
| `--access` | `full`（默认）允许写文件和执行命令，直接执行时 XBridge 对收到的工具权限请求自动批准一次。`read-only` 使用引擎沙箱并限制写入，隔离效果取决于档案和引擎。续接时必须与会话一致，否则 `binding_mismatch` |
| `--accept-unverified-isolation` | 仅对 `read-only`：允许对隔离尚未验证的档案提交。只有 JSON 布尔值 `true` 表示已验证，字符串和数字均按未验证处理。此选项不能跳过沙箱、权限开关或模型约束 |

交接资料随第一条业务输入发送。若目标线程已经建立，交接正文却在投递前被撤回或拒绝，排队的后续任务会以 `resume_failed` 结束，之后按任务 ID、会话 ID 或原生 ID 继续也会被拒绝。交接续聊需要目标引擎确认接收（`delivery=acknowledged`）。放弃未知结果可以解冻会话，不能补充接收证据。投递未知时先核对目标线程，避免重复发送。

回执示例（任务已可靠受理，尚未派送）：

```json
{
  "schema_version": 1, "ok": true, "request_id": "req-1", "job_id": "job_…", "session_id": "ses_…",
  "engine": "agy", "state": "queued", "delivery": "not_sent", "hold": null, "attempt_id": null,
  "native_session_id": null, "native_turn_id": null, "last_seq": 1,
  "controller": {"id": "client-a", "epoch": 1}, "session_frozen": null, "next": null, "replayed": false
}
```

`replayed: true` 表示本次是重复请求，返回原任务的当前状态。服务重启后，尚未派送的任务可能处于 `hold`。用原请求 ID 和原内容恢复时，服务按当前档案重查隔离条件。若只读档案尚未验证，本次请求仍需显式传入 `--accept-unverified-isolation` 才能释放任务。已投递任务只返回回执。

新提交和释放 `hold` 时，服务会比较磁盘和启动时加载的档案。若本次访问级别的沙箱、AGY 免确认开关或 Codex 固定模型、强度发生变化，返回 `binding_mismatch`。只读任务还会比较隔离验证标记。旧服务无法执行这些检查时，新 CLI 返回 `service_unavailable`。先用 `status --request-id` 核对原请求，处理完已有任务，再用当前 CLI 重启服务。

### 控制原任务

```sh
xbridge submit ENGINE (--steer JOB [--expect-turn TURN] | --edit JOB) --prompt-file F --request-id R --json
xbridge submit ENGINE --respond JOB --question-key KEY --prompt-file F --request-id R --json
xbridge submit ENGINE (--promote JOB | --release JOB | --reconcile JOB) --request-id R --json
```

每项独立操作使用独立的请求 ID。相同请求重放原控制回执，不重复写入。可用 `--take-control --expect-epoch N` 显式接手。控制只作用于指定任务所在的 XBridge 会话。

| 动作 | 回执与边界 |
|---|---|
| `--steer` | 直接执行的活动任务。Codex 校验当前轮，接纳后返回 steered。AGY 的 written 表示已写入，需等待原任务结算。等待权限或用户回答时暂停插话 |
| `--respond` | 将明确的业务答案写回原请求，返回 `answered`。问题、任务、连接或控制权变化时拒绝旧请求。等待原任务继续执行，无需另发 prompt |
| `--edit` | 仅替换等待中的任务正文。已入原生队列时核对消息身份和原文。交接任务若需改写，撤回后重新交接 |
| `--promote` | 提到所在队列的队首。原生队列提交全量 ID 排列，不改变其余消息的相对顺序。遇到并发修改或回执不明时需重新核对 |
| `--release` | 释放空闲的受管会话。桌面观察连接只解除本地绑定。活动工作、未决状态或本地排队会阻止释放 |
| `--reconcile` | 有客户端消息 ID 的 Codex 未知任务，重新核对原生队列与历史。没有重新提交。用 status / result 读取后续结果 |

`effect=unknown` 返回退出码 8。不要自动换请求 ID 重新发送，也不要把插话改成排队。桌面原生队列沿用原线程的模型和权限。每个会话最多交出一条未结算的 XBridge 任务，后续任务保留在本地队列。

#### 回答业务问题

当任务处于 `waiting_permission` 时，`status` 和 `wait` 的任务视图提供 `pending_requests` 数组。每个请求有一个临时 `key`。仅 `kind=question` 且 `answerable=true` 的请求支持回答。AGY 支持 `ask_question` 表单中的一道或多道固定单选题，以及旧版的 `interaction_` 选项问题。Codex 支持单题或多题。工具权限申请、保密问题、不支持的表单仍按原策略处理。

对需要中途提问的 Codex 任务，可在新建时指定 `--route direct --profile questions`，之后用相同档案续聊。内置档案为线程启用 `features.default_mode_request_user_input`，并将 `message_user` 加入 `features.code_mode.excluded_tool_namespaces`，使提问工具可以独立于代码执行工具使用。它不修改 Codex 的配置文件。自定义同名档案优先。原生客户端版本和模型会影响工具是否可用；只有出现 `pending_requests` 才需要回答。若引擎以普通文本提问并结束本轮，核对结果后用 `--resume` 继续。

```json
{"key":"ask_…","kind":"question","answerable":true,"fields":[
  {"id":"color","question":"选择配色","options":[{"id":"blue","label":"蓝色"}],"allow_text":false}
]}
```

- 单题的答案文件写入选项 `id`，如 `blue`。当 `allow_text=true` 时也可以填写自由文本。多题使用 JSON 对象，键为每个 `fields[].id`，值为字符串，如 `{"color":"blue","note":"保留原配色"}`。每个题号必须恰好出现一次。缺题、重复题号、多余题号或无效选项都会被拒绝。
- 用 `--prompt-file -` 从标准输入读取答案。写入前核对当前请求，重复相同的请求 ID 只重放回执。遇到 `wrong_target` 时重新查询待答列表。答案不会单独写入控制事件或回执，原生引擎可能在回复、工具输出或历史中引用答案。请勿传入凭据。

### status

```sh
xbridge status [JOB_ID | --request-id R] [--all] [--limit N] [--json]
```

指定任务 ID 或请求 ID 时返回任务视图。不指定时列出本调用端最近的任务。`wait` 的 `jobs` 使用同一视图。

| 用途 | 关键字段 |
|---|---|
| 确认目标 | `job_id`、`engine`、`profile`、`workspace`、`access`、`session_id`、`native_session_id`、`native_turn_id`、`attempt_id`、`controller` |
| 决定下一步 | `state`、`delivery`、`cancel`、`hold`、`session_frozen`、`error`、`next`。`blocked_by` 指向需要先处理的前序任务，`pending_requests` 列出当前任务待处理的请求 |
| 跟踪连接 | `service.running`、`connection`（`live`、`lost`、`idle_attached`、`observer`、`none` 或 `unknown`）、`observers`、`last_seq`、`last_native_at`（最后一次原生证据的时间） |
| 核对结果 | `result` 为 `pending`、`complete`、`partial` 或 `missing`。`business_inputs` 统计原任务的派送意图次数，原生端是否收到要核对 `delivery`。插话写入次数由 `steer_writes` 单独统计 |
| 跟踪队列与交接 | `route`、`branch`、`parent_job`、`client_message_id`、`queued_submission_id`。`queue_order` 只决定尚未交出的本地任务顺序 |

桌面连接显示 `observer`。桌面任务的 `native_queued` 表示原生入队，`running` 表示已关联到轮次，`reconciling` 表示重启或手工核对中。

### wait

```sh
xbridge wait JOB [JOB ...] [--any | --all] [--timeout SECONDS] [--json]
```

默认 `--any` 在首个任务结束时返回。`--all` 等待所有任务结束。等待期间任一任务需要处理时都会提前返回。按输入顺序去重任务 ID，`jobs` 返回各任务的状态视图，`ready` 列出已结束的任务 ID，`attention` 列出需处理的 ID。对已结束的任务另用 `result` 核对状态、完整性及正文。重复执行 `--any` 时只传尚未结束的 ID。

| `reason` | 退出码 | 处理方式 |
|---|---|---|
| `terminal` | 0 | 已达到等待条件，结束的任务可能成功、失败或被撤回 |
| `unknown` | 8 | 核对原生记录，不重新派送 |
| `input_required` | 10 | 查看 `pending_requests` 和 `next`，只回答受支持的业务问题 |
| `blocked` | 10 | 查看暂停、冻结或未确认的取消请求。若 `blocked_by` 有值，先查询该前序任务 |
| `service_not_running` | 10 | 服务已停止，手动启动后核对原任务 |
| `timeout` | 10 | 达到本次等待的总时限，任务继续执行。设为 0 立即检查，不指定则持续等待 |

若多种情况同时出现，优先报告结果未知、服务停止、待输入、受阻，最后判断终态和超时。等待不会接手控制权，也不会取消任务。

若已结束的任务因迟到消息导致会话冻结，该任务同时列入 `ready` 和 `attention`。单独等待它或用 `--all` 等待它和其他运行中的任务时，返回 `blocked`。先核对 `result` 和 `session_frozen.job_id`，确认后由控制者对该任务执行 `cancel` 解冻。解冻保留已降级的结果。

### watch

```sh
xbridge watch JOB_ID [--after SEQ] [--jsonl] [--no-follow] [--timeout S]
```

每行输出一个 JSON 对象。`--timeout` 取正秒数，限制连接连续无数据的等待时间。只回放已有事件用 `--no-follow`。需要限制等待总时长时用 `wait --timeout`。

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
  "permissions": [{"key": "…", "kind": "permission", "outcome": "allowed", "by": "access_full"}],
  "completeness": "complete", "evidence": {"source": "live", "connection_id": "…", "native_session_id": "…",
  "native_turn_id": null, "rpc_id": 3, "first_progress_seq": 8, "business_inputs": 1},
  "gaps": [], "error": null
}
```

`text`：ACP 拼接本轮可见消息，保留有效正文的原始空格和换行。拼接后只有空白字符时，正文为 `null`，正常结束时记录 `empty_reply`。Codex 优先取最后一条 `final_answer`，忽略 `commentary`。只有阶段性答案或未完成的文本流时保留文字并标为 `partial`，缺少阶段字段的旧回复仍可使用。实时、历史补录和桌面执行采用相同规则。

Codex 已返回最终正文，但终态条目为空且无法核实同轮历史时，`result` 会保留正文和来源，并在 `gaps` 中标记 `turn_history_unverified`。若目标轮次的条目缺少 `type`、类型值不是字符串或仅含空白，首次结算和 `--reconcile` 也按待核实处理。仅从历史中取得的最终答复也会保留。此时即使 `native_status=completed`，任务仍为 `outcome_unknown`、`final=false`、`completeness=partial`。`wait` 和 `result` 返回退出码 8，会话暂停派送，`--handoff` 返回 `wrong_target`。

已确认轮次的 Codex 连接在终态前断开时，已收到的正文也可按原任务继续核对。历史暂时缺少答复时保留原文和来源。标记为 `partial_answer` 的阶段性文字或未完成文本流不能作为最终答复交接。后续历史省略已识别的委派或其他输入时，仍保留 `shared_turn`。

用 `xbridge submit codex --reconcile JOB --request-id CHECK_ID --json` 核对原任务，再查 `wait` 和 `result`。每次核对只查一遍原轮次，不重新派送。记录仍不完整时保留待核实状态，稍后再次核对请换用新的控制请求 ID。交接使用核实后 `result.text` 中的正文，要求 `state=completed` 且 `completeness=complete`。

若已收到实时最终答复，后来同轮历史显示的正文不同，仍保留实时终稿和原来源。若仅有历史暂存的正文（`evidence.source=reconcile` 且 `gaps` 含 `turn_history_unverified`），同一输入的轮次记录补齐并核实后，优先使用该轮最后一条有效的 `final_answer`。

Codex 同一轮若还收到其他用户消息、跨线程委派或自动化任务，`gaps` 会包含 `shared_turn`。此时即使任务已 `completed`，有正文的结果也只标为 `partial`，`--handoff` 返回 `wrong_target`。请先核对原生轮次。本任务通过 `--steer` 发出的插话和普通工具回执不触发此限制。

若问答或审批已取消，或审批被拒绝，即使引擎正常返回正文，结果也会标为 `partial`，记录 `permission_refused_during_turn` 并拒绝交接。Codex 的 `--reconcile` 按原执行尝试保存的问答和审批记录做相同判断。仅有 `cancel=too_late` 不会使结果降级。

若只查到提问或审批请求，查不到处理结果，`gaps` 会包含 `permission_unresolved`。Codex 结算时按工具类型和 ID 核对本次尝试与对应原生轮次。即使本地没有启动记录，原生记录明确显示工具仍在执行（`inProgress`）且找不到同一工具的结束记录时，也会标记 `tool_calls_unfinished`。这两种情况下，已返回的正文可供核对，不能用于 `--handoff`。请查看原生轮次，不要重发任务或答案。

待核实期间，若后一次历史漏掉先前未结束的工具，原任务继续保留 `turn_history_unverified`，可稍后再次核对。每个工具都需要同轮、同类型、同 ID 的结束记录。若旧版待核实结果只留下 `tool_calls_unfinished`，没有保存未结束工具的身份，重查时仍保留该缺口，不能交接。

若 Codex 任务在旧版 XBridge 中断连，且 `state=outcome_unknown`、`delivery=acknowledged` 并已有正文，首次重查前请核对 `status` 和 `result` 的 `attempt_id`，以及 `result.evidence` 里的 `native_session_id` 和 `native_turn_id`。若 `gaps` 含 `connection_lost` 却没有 `turn_history_unverified`，记下这项线索。重查会更新 `gaps`，不能仅凭当前标记判断任务版本或来源。

从 `xbridge watch JOB --no-follow --jsonl` 的输出中筛选同一 `event.attempt_id`。找到 `data.reason=connection_lost` 的 `job.outcome_unknown` 事件，再查看此前 `item.started` 或 `item.completed` 中 `data.type=functionCallOutput` 的 `data.id`。若本地只有类型和 ID，原生同轮历史又省略了该条目或也只剩类型和 ID，重查无法区分委派与普通工具回执。`evidence.source` 只说明正文从哪里取得，不能证明该轮没有其他输入。

服务按保存的结果和完整性判断 `--handoff`，不区分人工和自动调用。上述来源不明的旧任务可能显示 `complete` 并交接成功。主控端应保留正文，先提示用户核对原生同轮的条目来源，不自行交接或重新派单。升级不会重新结算旧结果，详见[升级说明](../README.md#从旧版升级)。

AGY 1.6.4 在无法选定模型时可能只返回一条执行器初始化失败的警告，仍以 `end_turn` 结束。对仅含这条已知诊断且没有工具调用和用量的单次请求，XBridge 保留原始事件和 `stop_reason`，标记为 `failed`、`engine_unavailable` 和 `missing`，不把警告作为答案交接。

`gaps` 包括 `partial_answer`、`tool_calls_unfinished`、`final_text_missing`、`empty_reply`、`permission_refused_during_turn`、`late_activity_after_stop`、`delivery_unknown`、`outcome_unknown`、`service_restarted`、`abandoned_unknown`、`not_sent`、`cancelled_before_dispatch`、`rejected_by_engine` 等。`result` 是执行回执，用户目标是否达成要由指挥端另行核对。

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
| `already_requested` | 直接执行已有取消在途或尚未获确认，不重复发送原生中断 |
| `abandoned` | `delivery_unknown` / `outcome_unknown` 的任务，操作者放弃并解除会话冻结 |
| `acknowledged` | 已终态但因迟到的原生活动冻结了会话，确认后解冻 |
| `none` | 已终态，无动作 |

直接执行时，`cancel=requested` 或 `sent` 期间暂停回答，`wait` 继续等终态或超时。`cancel=unconfirmed` 时 `wait` 返回 `blocked`，应通过 `status` 或 `watch` 核对原任务。取消生效前若控制权转交导致 `rejected_stale`，新控制者可处理仍有效的问题。原生中断已发出后，迟到的问答和审批请求按协议回取消。只有引擎确认停止才记为 `confirmed`，若引擎仍正常完成则记为 `too_late`。

桌面等待中的输入会先核对消息 ID、队列 ID 和原文，匹配才定向删除，成功后为 `cancel=withdrawn`。若重启后仍为 `native_queued` 且 `cancel=unconfirmed`，可以在确认仍需撤回后用新请求 ID 再次请求撤回。已被原生客户端修改的消息请在原客户端处理。若已消费，需在原生客户端停止活动轮。放弃未知任务仅解除 XBridge 冻结，不能撤回原生客户端可能已接收的输入。

### service（管理命令）

`xbridge service run`（前台运行）、`xbridge service start`（后台启动）、`xbridge service stop [--force] [--json]`（等服务完全退出后返回，`--json` 回执带 `stopped`）。有运行中或排队中的任务时，`stop` 返回 `session_busy`；`--force` 会让运行中的任务进入未知状态。

## 错误与退出码

命令执行出错时，机器模式返回 `{"schema_version": 1, "ok": false, "error": {…}}`。`error` 包含 `code`、`message`、`stage`、`retryable`、`next`、`ids` 和 `details`。若命令行解析阶段就失败，`argparse` 将用法提示写到 stderr，stdout 可能为空。

| 退出码 | 错误码 |
|---:|---|
| 0 | 命令完成。任务是否成功要看 `state`，结果是否完整要看 `completeness` |
| 1 | `internal_error` |
| 2 | `invalid_argument`（含 argparse 用法错误） |
| 3 | `service_unavailable`、`storage_failure` |
| 4 | `request_conflict`、`session_busy`、`stale_controller`、`not_controller`、`wrong_target`、`binding_mismatch`、`permission_denied`、`isolation_unverified` |
| 5 | `not_found` |
| 6 | `event_gap`、`cursor_ahead`、`slow_consumer` |
| 7 | `engine_unavailable`、`engine_protocol_error`、`auth_required`、`resume_failed` |
| 8 | `result` / `watch` / `wait` 遇到 `delivery_unknown` 或 `outcome_unknown`，控制回执为 `unknown`，或 `cancel` 直接返回 `unconfirmed` |
| 10 | `result` 的任务尚未结束；`watch` / `wait` 在需要处理、超时或离线时提前返回 |

## 事件类型

| 类别 | kind |
|---|---|
| 任务 | `job.accepted` `job.opening` `job.held` `job.released` `job.completed` `job.failed` `job.cancelled` `job.rejected` `job.abandoned` `job.delivery_unknown` `job.outcome_unknown` |
| 投递 | `attempt.created` `delivery.intent` `delivery.written` `delivery.acknowledged` `attempt.quiet` |
| 引擎与会话 | `engine.attached` `engine.waiting_capacity` `session.opened` `session.reused` `session.open_unknown` `session.frozen` `session.unfrozen` |
| 控制与观察 | `control.transferred` `control.intent` `control.applied` `control.answered` `control.rejected` `control.unknown` `steer.written` `observer.attached` `observer.detached` |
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
- Codex 档案的 `thread.model`、`thread.config.model` 或 `thread.config.model_reasoning_effort` 有值时只走直接执行。例如在已有档案的 `thread.config` 里设置 `"model_reasoning_effort": "high"`。显式选择或会话已绑定的模型优先，否则两处模型设置须一致。新建、恢复和分支时，若目标端未确认所选模型或强度，任务以 `binding_mismatch` 和 `not_sent` 结束。已发送到原生队列的消息仍可回查。
- `engines.<name>.args_by_access` 按访问级别追加启动参数，每档使用字符串数组。AGY 的 `read-only` 必须启用 `--sandbox`，默认已添加。只有在允许工具免确认执行的环境中，才将 `engines.agy.args_by_access.full` 设为 `["--dangerously-skip-permissions"]`。不要加在共用的 `command` 中。若 AGY 只读命令缺少沙箱或 ACP 只读命令启用了免确认开关，提交时返回 `permission_denied`，已受理的任务在派送前也会重查。允许未验证的隔离不能跳过这项检查。
- `engines.agy.session.mode`：默认 `default`（AGY 1.5.30 在该模式下对写文件和终端命令发权限请求）。新建或恢复 ACP 会话后用 `session/set_mode` 切换到该模式；引擎未提供该模式时任务失败，不会发送任务。设为 `null` 则沿用引擎自己的默认模式。
- 前台服务、自动拉起的服务以及 `doctor` 启动引擎命令时，只继承固定环境变量（`HOME`、`PATH`、`USER`、`LANG` 等）和 `service_env_passthrough` 中列出的变量。后者作用于所有引擎，仅填写需要共享的变量名。档案的 `engines.<name>.env` 可以单独覆盖或删除变量，值为 `null` 时删除。
- 旧配置的 `limits.stderr_tail_bytes` 不再生效。握手失败时仅保留错误码与 stderr 字节数等诊断信息。已存在的状态库记录保持原样。
- `version_command`：可选，完整的版本检查命令，替代 `[command[0], *version_args]`。
- AGY 方案 A：`"command": ["agy", "acp", "--process-per-session"], "process_mode": "shared"`；方案 B：`"command": ["agy", "acp"], "process_mode": "per_session"`（默认）。
