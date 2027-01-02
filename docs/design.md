# XBridge 会话控制与桌面协同

XBridge 是同一 macOS 用户下的本地服务。主控端 A 通过 CLI 提交任务，服务持有被控端 B 的原生 stdio 连接。主控端退出后，任务在服务里继续执行。另一个调用端可以按游标接回、读取结果，或在取得控制权后取消。

本文描述当前代码实现的设计。命令和 JSON 字段见 [contract.md](contract.md)。

## 1. 边界

| 范围 | 当前实现 |
|---|---|
| 主控端 A | Claude Code 和 Codex 插件通过 Skill 调用随包 CLI，其他本机程序也可直接调用 CLI |
| 被控端 B | AGY 走 ACP v1，Codex 直接执行走 App Server 稳定 API。Codex 原生队列在独立的观察连接上启用实验能力 |
| 推理与凭据 | 引擎按当前账号和配置与模型服务通信。XBridge 通过 stdio 交付任务，原生客户端负责认证 |
| 会话来源 | 管理本服务创建、分支或显式指定的原生会话。桌面保留当前轮次的写权，XBridge 只向原生队列提交后续输入 |
| 访问边界 | `--access full`（默认）允许写文件、执行命令。`--access read-only` 依赖引擎沙箱和审批限制写入，隔离效果按档案验证。两档都可能读取工作区外文件，都不代答用户问题 |
| 未提供 | Claude Code 或 ZCode 被控端、MCP 服务、接管外部正在执行的轮次、Shared Server、Remote Control、跨机恢复、动态审批、LaunchAgent |

## 2. 进程与所有权

```text
调用端 (xbridge CLI / Skill)  ──Unix Socket──▶  XBridge 服务（每用户单实例）
                                                ├─ SQLite（WAL，同步 FULL）
                                                ├─ SessionRuntime × N（每会话串行派送）
                                                └─ Host × M ──stdio──▶ agy acp / codex app-server
```

- 服务持有每个原生子进程的 stdin 写端和 stdout/stderr 读端。子进程以独立进程组启动（`start_new_session`），父进程的管道句柄不可继承，调用端退出不会关闭这些管道。
- stdout 按行解析。持续排空 stderr，仅统计字节数。连接记录的 `argv` 只保存可执行文件路径，避免自定义启动参数或诊断原文进入回执与状态库。
- 每条原生连接只有一条串行写入路径（连接级写锁）。请求 ID 只在本连接内有效，原生端发来的 ID 保持原始的字符串或整数类型。
- 服务通过 `flock` 保证单实例，状态目录权限为 0700，Socket 权限为 0600。
- 调用端在沙箱里（例如 Codex 的只读或工作区写入模式）时，既不能拉起服务（状态目录不可写），默认也连不上 Socket（AF_UNIX 被拒），CLI 返回 `service_unavailable` 并给出处理办法。要支持这类调用端，服务须在沙箱外启动，调用端沙箱放行状态目录下的 Socket（Codex：`--allow-unix-socket`）；服务空闲退出后，沙箱里的调用端无法再拉起它。
- 主动关闭原生进程时先关 stdin，等待 `close_s`；仍未退出则向进程组发 SIGTERM，再不退出发 SIGKILL。连接记录的 `close_reason` 末尾注明结束方式：`eof_exit`（关 stdin 后自行退出）、`sigterm`、`sigkill`、`still_running`。引擎自行退出后，组内仍在运行的子进程不会被清理（Codex 启动时检查插件市场的 `git ls-remote` 会因此多存活几秒）。

## 3. 实现决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 语言与依赖 | Python ≥ 3.11，仅标准库（asyncio、sqlite3、Unix Socket、subprocess） | 交接文档首选，不引入长期依赖 |
| 状态目录 | `$XBRIDGE_HOME`，默认 `~/.xbridge`：`xbridge.sock`、`xbridge.db`、`service.lock`、`logs/`、`config.json` | 路径短、无空格，满足 macOS Socket 路径长度限制 |
| 服务启动 | `submit`、`cancel`、`doctor --handshake` 按需拉起；`status`、`wait`、`watch`、`result` 不拉起服务，服务不在时直接只读 SQLite。旧服务仍在退出（持有单实例锁）时，等锁释放后再拉起；`service stop` 等服务完全退出后才返回 | 查看历史不应触发恢复或派送；停止后立即提交不会撞上正在退出的旧服务 |
| 空闲退出 | 会话空闲 `session_release_s` 后释放原生会话；进程无会话时关闭；全部空闲 `service_exit_s` 后服务退出 | 各条件同时满足才回收，不单凭计时 |
| 调用端身份 | `--client-id` 或 `$XBRIDGE_CLIENT_ID`，默认 `local-user` | 请求去重和控制权都按这个身份划分 |
| 控制权转交 | 修改型请求附带 `--take-control --expect-epoch N`，按当前代次原子转交 | `wait`、`watch` 等只读操作不转交控制权 |
| 同会话排队 | 每个会话一个持久 FIFO 队列，一次只派一条，可显式调序 | 桌面协同只交出队首，其余任务仍由服务持有 |
| 进程组织 | 默认 `process_mode: per_session`，可配置为 `shared`。ACP 同会话的后续独立任务换用专属连接并恢复原生会话 | 防止仅带会话 ID 的旧消息串入下一轮 |
| 原生进程上限 | `limits.max_engine_processes`，默认 4。新会话需要新进程且已达上限时，先提前释放最久未用的空闲会话（之后可冷恢复，关闭原因记为 `capacity:…`）；没有可释放的就停在 `opening` 等待，并记录 `engine.waiting_capacity`，等待中可撤回 | 实测每个空闲进程常驻约 130–240 MB；没有隔离证据时限制并发 |
| Codex 线程参数 | `approvalPolicy: never`；`sandbox` 按访问级别取 `sandbox_by_access`（full → `danger-full-access`，read-only → `read-only`）；建线程和恢复后核对引擎回报的实际值，不一致就拒绝派送 | 不依赖用户全局配置；无人值守时不产生审批 |
| AGY 权限请求 | full 下，XBridge 对收到的工具权限请求自动选“允许一次”，记录 `permission.auto_allowed`。AGY 自行批准的操作可能不会请求 XBridge。read-only 默认加 `--sandbox`，权限请求按 `policy.permission` 挂起或拒绝 | 不同权限分开启动进程。只读命令混入 `--dangerously-skip-permissions` 时，在受理和启动引擎前拒绝。配置预览与派送使用相同的参数组合规则 |
| 进程与访问级别 | 原生进程按（引擎、档案、访问级别）区分，不同访问级别的会话不共用进程 | 启动参数可能不同 |
| 访问级别与会话 | 会话的访问级别由第一个任务决定，用不同级别续接报 `binding_mismatch` | 同一原生会话不在两种权限之间切换 |
| 隔离门槛 | 仅对 `read-only`：档案 `isolation_verified: false` 时拒绝提交，除非显式传 `--accept-unverified-isolation` | `full` 不承诺边界，无需门槛 |

### 桌面协同

Codex 原生队列只传输入，沿用桌面端的模型、思考强度、权限和工具。自动模式下，只有允许 full 且未固定模型和强度时才可排队。符合条件的首次指定持久线程默认走队列，恢复自己管理的线程则只在原生端明确返回已有写入者时切换。指定 direct 或固定了模型、强度时，遇到占用就停止派送。重启后仅对尚未发送的任务重查档案，已投递的消息仍按原编号核对。

```text
已持久化的请求
    ├── 直接执行 → 新建、恢复或分支 → 发送输入 → 监听当前连接
    └── 桌面协同 → 核对线程和工作区 → 原生队列 → 关联用户消息和轮次
                                                  ↓
                                       保存任务结果、释放下一条
```

- 观察连接按引擎、档案和权限复用，只读线程和队列、追加和管理已绑定的排队输入。不会调用 `thread/resume`、`thread/queue/start`、`turn/start` 或中断外部轮次。原生端无人加载线程或暂停队列时，消息可能长期等待。
- 标准 Codex 观察连接每次启动时，从对应 CLI 导出一次包含实验字段的协议。按方法、必填参数、回执和历史中的消息标识检查，跟随响应的类型引用。每次入队前，再读取目标线程的队列和最近一轮完整历史，确认能查回结果。缺失核心能力时在创建派送尝试前失败。某项可选控制缺失时只阻止该操作。
- 已有任务恢复时保留历史查询路径。若升级后无法读取队列，仍然用原消息 ID 查询历史。找到对应轮次就继续核对，无法确认则冻结。调序写出后若无法读回新顺序，控制回执保留为 `unknown`。
- Codex 发送前保存独立的 `clientUserMessageId`。入队回执里的 `queuedSubmission.id` 用于编辑、调整位置和撤回。历史用 `thread/turns/list` 的 full 视图按 `userMessage.clientId` 寻找目标轮次，再关联原生 Turn ID。消息 ID 只用于核对，重复请求由 XBridge 自己拦截。
- 观察进程可能把其他进程正在执行的轮次显示为 `interrupted`。跨进程核对要求匹配身份、终态和结束时间。消息暂时消失时等待历史同步，证据不足则冻结。当前端修改正文或对同轮追加输入时，结果标为部分交付。
- 控制操作使用独立请求 ID。发送之前持久化控制意图，在写锁内再次核对任务和控制代次。调序需要完整队列 ID，提交前再次核对快照，提交后检查实际顺序。上游没有跨进程的条件写入，桌面同时调整时仍有竞争窗口。

## 4. 状态模型

任务的生命周期、投递、取消、暂停和会话冻结分开存储。下图是展示视图：

```text
queued ─▶ opening ─▶ dispatching ─▶ running ⇄ waiting_permission ─▶ completed | failed | cancelled
  │          │            │             │
  │          │            └─────────────┴─▶ delivery_unknown | outcome_unknown ─(cancel)─▶ abandoned
  ├─(cancel)─┴─▶ cancelled（withdrawn，未发送）
  └─(控制权转交)─▶ rejected（未发送）
```

| 维度 | 取值 | 含义 |
|---|---|---|
| `state` | `queued` `opening` `dispatching` `running` `waiting_permission` | 尚未结束 |
| | `native_queued` `reconciling` | 原生队列已收下，或正在核对原生记录 |
| | `delivery_unknown` | 不确定原生端是否收到业务输入。不会重发，会话冻结 |
| | `outcome_unknown` | 原生端确认收到，但未观察到终态、同轮历史待核实或出现复用轮次等异常。不会重跑，会话冻结 |
| | `completed` `failed` `cancelled` `rejected` `abandoned` | 终态。`abandoned` 表示操作者放弃了一个未知结果的任务 |
| `delivery` | `not_sent` → `intent` → `written` → `acknowledged`；或 `rejected` | 只升不降。`intent` 在写管道前落盘；`acknowledged` 需要原生证据 |
| `cancel` | `none` `requested` `sent` `unconfirmed` `confirmed` `too_late` `withdrawn` `rejected_stale` `abandoned` | 取消请求与真实终态分开记录 |
| `hold` | `service_restarted` `session_open_unknown` | 重启后保留未发送任务，等调用端用原请求重新确认 |
| 会话冻结 | `delivery_unknown` `outcome_unknown` `late_native_activity` | 冻结期间同会话不出队；由控制者对相应任务执行 `cancel` 解除 |

投递证据：ACP 以本次 prompt 写入后该会话的第一条进展更新为准（`agent_message_chunk`、`tool_call` 等；`usage_update`、命令列表等不算），或以 prompt 响应本身为准。Codex 以 `turn/start` 返回的 Turn ID 或 `turn/started` 为准。

## 5. 派送路径与检查点

1. **受理**（一个 SQLite 事务）：按 `(client_id, request_id)` 去重，摘要覆盖全部原始字段，任何字段变化都报 `request_conflict`；然后校验控制权，写入任务和 `job.accepted`、命令回执。原生 IO 发生在事务之外。
2. **出队**：会话未冻结、队首任务未暂停、控制代次与提交时一致、没有待处理的取消请求。
3. **打开会话**。没有原生 ID 时新建（`session/new` / `thread/start`），拿到 ID 立刻落盘。有 ID 时，ACP 优先 `session/resume`，否则 `session/load`。Codex 直接执行走 `thread/resume`，桌面协同走只读核对。恢复失败时保留原会话绑定。
4. **写前复核**：在连接写锁内、真正写入前同步执行，再核一次控制代次和取消状态。交接任务还要确认来源仍已完成、结果完整且有正文。通过后落盘 `delivery.intent`。来源降级时拒绝交接，目标引擎不会收到该次输入。
5. **写入后**：落盘 `delivery.written`，持续消费事件直到原生终态；写不进去或连接中断时进入未知状态。
6. **结算**：ACP 若仍有未结束的工具调用，等待它们结束（`settle_s`），超时则记为缺口。Codex 直接执行完成后，若缺少最终答复或终态条目为空，用 `thread/read` 核对同轮输入和工具状态。已有完整实时答复时保留其正文和来源，缺失或不完整时才从历史补录。实时和历史均优先取 `final_answer`，排除 `commentary`，阶段性回答保留为部分结果。结果、任务终态和终态事件在同一事务中写入。

ACP 会话在两个独立任务之间保留短暂间隔（`acp_next_prompt_guard_s`，默认 0.5 秒）。若上一轮结算后仍收到进展，记录 `native.late_activity` 并冻结会话。下一轮派送前释放旧连接上的会话，换一条连接按原 ID 恢复。旧进程无法向新任务写入更新，代价是续聊多一次引擎启动。恢复失败时不另开会话。同一任务内的插话和回答继续使用原连接。

首次认领原生线程若始终未打开、未派送且所有尝试均已失败，允许控制者用 `--native-session` 纠正目录并重新核验。已验证的绑定保持不变。分支或交接没有建立原生会话即告失败或被撤回时，新提交和已经排队的续聊均拒绝派送。

### 插话、分支与交接

只有直接执行的活动任务允许插话。Codex 把当前 Turn ID 作为 `expectedTurnId`，并核对回执。AGY 同一会话可保持多个挂起的 prompt，全部响应后才结算，保留任一请求的错误和取消。权限或业务问答未处理时拒绝插话。

原生分支使用 Codex 的 `thread/fork` 或 AGY 声明支持的 `session/fork`。Codex 指定原任务的最后一轮，AGY 只接受当前会话末端。另一种方式是交接：在目标引擎新建会话，把选中任务的最终可见输出封装成参考资料，记录父任务，不复制消息历史、工具日志或隐藏推理。

原生分支在创建时取得历史，交接会话在收到首条输入时才取得资料。服务按 `branch` 找到创建会话的任务，在受理续聊和出队时检查来源。即使原生 ID 已分配，交接后的续聊也须等首次输入有 `acknowledged` 证据。原任务因结果未知被冻结时，放弃只解除冻结，原来的投递记录仍决定后续任务能否执行。

## 6. 控制权

- 每个会话记录 `controller_id` 和单调递增的 `controller_epoch`；新会话的提交者以 epoch 1 成为控制者。
- Codex 内置 `questions` 和 `default` 使用同一组原生线程。按原生 ID 认领时同时检查这两个档案，已绑定的线程沿用原档案、控制者和访问级别。用户自定义的档案仍按各自的配置查找。
- 非控制者的修改型请求会被拒绝：曾经持有过控制权的报 `stale_controller`，从未持有过的报 `not_controller`。读操作不检查也不改变控制权。
- `--take-control --expect-epoch N` 在受理事务里做 CAS。成功后：旧代次排队中的任务转为 `rejected`；旧代次已受理、尚未写出的取消转为 `rejected_stale`；每个未结束任务追加 `control.transferred`。
- 写管道前还会再核一次（见第 5 节第 4 步）。等待原生轮次 ID 的取消也走同一条检查路径。已经写出的动作不能通过转交控制权撤回。
- 服务重启不会提升 epoch。重启前已受理、未发出的动作进入 `hold`，需要调用端重新确认。服务空闲 `service_exit_s` 后会自动退出、下次调用再拉起，重启是常态；若重启即提升 epoch，调用端每次隔一段时间回来都得先取得控制权。

## 7. 事件与观察

- `wait` 在服务内订阅状态变化，注册后读取一组任务的状态。任务结束、出现问题、暂停、冻结或取消未确认时重新判断。超时按总时长计算，调用端断开会移除等待，不影响任务。离线时只读取已保存的状态。
- 每个任务有独立的事件序号，跨尝试单调递增，从 1 开始。事件先在事务中落盘，提交后再广播。
- 事件的 `source` 字段：`service`（XBridge 自身）、`live`（原生实时）、`replay`（`session/load` 回放的历史）、`reconcile`（事后读回）。
- `watch --after N`：先注册观察者，再从 SQLite 回放 `seq > N` 的事件，然后转入实时；按序号去重，衔接处不漏事件。每行标注 `delivery: backlog | live`。
- 慢观察者：有界队列只起通知作用，队列满时观察者标记为落后，发送端改从 SQLite 按游标补读。写入客户端 Socket 停滞超过 `observer_stall_s` 时只断开该观察者，客户端可从最后确认的序号重连。
- 未结束任务记录观察者的接入和断开（`observer.attached` / `observer.detached`，带当前观察者数），用于证明“断开之后仍有新处理”。
- 不保存隐藏推理：ACP 的 `agent_thought_chunk` 只记录字符数；Codex 退订 reasoning 增量，reasoning 条目只记录 ID。

## 8. 两个适配器

| 环节 | ACP（AGY） | Codex App Server |
|---|---|---|
| 握手 | `initialize`，protocolVersion 1，不声明 fs/terminal 能力 | `initialize` 后发送 `initialized`，退订 reasoning 增量。仅桌面观察连接启用 `experimentalApi` |
| 新建 | `session/new {cwd, mcpServers: []}`；可选 `session/set_mode` | `thread/start {cwd, ephemeral: false, sandbox, approvalPolicy}` 并核对回报 |
| 恢复 | `session/resume` 优先；它失败（AGY 读不到会话时回 -32603）或未声明时改用 `session/load`（回放标记为 `replay`，`session.opened` 记 `resume_fallback`），不会新建会话；配置了模式时再次 `session/set_mode` | `thread/resume {threadId, cwd, excludeTurns: true}`，核对 cwd |
| 发送 | `session/prompt` 长请求，用 `stopReason` 结算 | `turn/start` 提前返回 Turn ID，以 `turn/completed` 结算 |
| 取消 | 先对未决权限请求回 `cancelled`，再发 `session/cancel`，等原 prompt 返回 | 先对未决请求回 `cancel`，再发 `turn/interrupt`；Turn ID 未到时延后发送 |
| 异常 | 结算后出现进展更新 → 冻结会话 | 返回已结束轮次的 Turn ID → `outcome_unknown`（`native_turn_reused`） |
| 释放 | 引擎声明 `close` 能力时用 `session/close` | `thread/unsubscribe` |
| 不支持的反向请求 | `fs/*`、`terminal/*` 等回 -32601 | `item/tool/call`、`account/chatgptAuthTokens/refresh` 等回 -32601 |

工具审批按访问级别处理。`full` 下自动批准一次（见第 3 节）。`read-only` 下，`policy.permission = hold`（默认）时挂起，`reject` 时选择拒绝项。审批被拒后若只有空回复，结果记为缺口。

业务问题不自动作答。Codex 通过 `item/tool/requestUserInput` 提问。AGY 连接在握手时声明 `elicitation.form`，只接收本轮 `ask_question` 对应的 `elicitation/create` 固定单选题，按原始选项 ID 回答。旧版 AGY 通过 `session/request_permission` 发出、`toolCallId` 以 `interaction_` 开头的固定选项问题仍可用。

Codex 的问题可能早于 `turn/start` 回执到达。服务先暂存请求，确认所属轮次后再交给主控端。若先收到 `serverRequest/resolved`，按线程和请求 ID 移除对应请求。

服务为每次提问分配独立的 `key`。控制者用 `--respond` 回答时，在写锁内校验当前任务、代次和问题，再按原 RPC ID 回复。工具审批、通用表单和保密问题不走此入口。原生请求挂起时任务进入 `waiting_permission`，超过 `permission_timeout_s` 后服务发起取消。

直接执行的任务进入取消流程后，问题暂不可答，工具请求也不再自动批准。尚未写出的取消仍受控制代次约束。取消已发出或未获确认时，迟到的反向请求按各自协议结束，不重复发送任务中断。最终取消状态以引擎返回的终态为准。

## 9. 崩溃与恢复

服务启动时，把未正常结束的旧实例标记为异常退出。已有派送意图的桌面任务复用原尝试，只查队列和历史。直接执行的 Codex 任务在状态未知时可用 `submit codex --reconcile JOB` 主动核对。表中未知状态规则适用于直接执行路径。

已收到实时最终正文，但空终态快照无法从历史补全时，保存正文、来源和 `turn_history_unverified`，冻结会话。手工核对复用原尝试，按原消息 ID 和轮次 ID 查询一次完整历史，核对结束时间、输入与工具状态。核对期间任务保持 `reconciling`，没有新派送。证据仍不足时恢复冻结，证据齐全后按同轮记录判断完整性，保留实时正文和原连接的来源信息。

| 断点 | 重启后的处理 |
|---|---|
| 受理事务提交前 | 没有记录。调用端用原请求 ID 查询得到 `not_found`，可以安全重发 |
| 受理后、派送前 | 任务 `hold: service_restarted`。原请求重发后释放，不会自动派送 |
| 正在打开会话 | 若原生 ID 未落盘，记录 `session.open_unknown`，任务 `hold: session_open_unknown`；释放后新建会话，并在事件里注明上次结果未知 |
| 写入意图已落盘 / 已写入 | `delivery_unknown`，会话冻结，不重发 |
| 已有原生确认但无终态 | `outcome_unknown`，会话冻结，不重跑 |
| 旧原生进程仍在运行 | 用 PID 加进程启动时间核实身份后终止整个进程组，连接记为 `recovered:orphan_terminated`；PID 已被复用的只记录不处理 |

执行中的原生进程退出时，同样按“是否已有原生确认”进入 `delivery_unknown` 或 `outcome_unknown`。XBridge 不换进程、不换模式、不换引擎重试。

## 10. 存储故障

任何 SQLite 写入失败都会使服务进入存储故障状态：停止派送新任务，`submit`、`cancel` 返回 `storage_failure`，在线观察者收到通知行。自动审批决定或取消期间新到的请求写入失败时，服务不发送对应的自动答复。已在运行的原生执行不会被强行终止，但之后的事件无法落盘；服务重启后这些任务进入未知状态。

## 11. 可调参数

全部位于 `config.json`，按深合并覆盖默认值，键名见 [contract.md](contract.md#配置)。与安全边界相关的：`engines.<name>.isolation_verified`、`engines.codex.thread`、`policy.permission`。
