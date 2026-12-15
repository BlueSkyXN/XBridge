---
name: xbridge
description: "用 XBridge 插件委派、跟踪和取消本机 AGY 或 Codex 任务。支持向指定的 Codex 桌面线程排队、编辑或撤回待发消息、给直接管理的任务插话、分支和跨引擎交接。"
---

# XBridge 委派

XBridge 服务替你持有原生 Agent 的会话。提交后可以退出，之后按任务 ID 接回。

## 从插件运行

从宿主提供的本 Skill 目录（本文件所在目录）定位 [scripts/run.py](scripts/run.py)。将下文的 `<SKILL_DIR>` 换成该目录的绝对路径，保留双引号。用 Python 3.11 或更高版本运行，保持当前工作目录。首次可用以下命令查看帮助。

```sh
python3 -I -B "<SKILL_DIR>/scripts/run.py" --help
```

下文和错误提示里的 `xbridge` 都指上面的 `python3 -I -B "<SKILL_DIR>/scripts/run.py"`。每次在新 shell 里都写完整路径，无需安装 CLI、修改 PATH 或复制 Skill。字段和退出码见插件根目录的 [docs/contract.md](../../docs/contract.md)。

## 1. 开始前

1. 定一个本会话专用的身份 ID，例如 `claude-<会话标识>`，记下来。**之后每条 xbridge 命令都写成 `xbridge --client-id ID <子命令> …`**，`--client-id` 必须放在子命令前面。请求去重、按请求 ID 查任务和控制权都按这个身份划分；每条命令都在新 shell 里执行，`export` 的环境变量不会保留，所以不要依赖它。
2. 运行 `xbridge --client-id ID doctor ENGINE --json`，ENGINE 为 `agy` 或 `codex`。`engines.ENGINE.discovered` 为 false 时，把 `gaps` 里的提示转告用户并停止。
3. 默认 `--access full` 允许写文件和执行命令。只做阅读和分析时加 `--access read-only`，并注意两个引擎都可能读取工作区外文件。续接同一会话要保持原访问级别。桌面排队使用原生线程的权限和模型，仅适用于允许完整权限的任务。
4. 用 `read-only` 时，如果档案的 `isolation_verified` 为 false，提交会返回 `isolation_unverified`；只有用户在本次对话里明确同意后，才加 `--accept-unverified-isolation`。
5. 你在沙箱里运行时（例如 Codex 的只读或工作区写入模式），不能自己拉起服务，默认也连不上服务的 Socket。报错里有 `denied` 或 `cannot prepare` 时，把错误的 `next` 原样转告用户：服务要在沙箱外用 `xbridge service start` 启动，调用方沙箱要放行状态目录下的 Unix Socket。

## 2. 提交

1. 把任务正文写进文件，写清目标、输入位置和期望的输出格式。不要把凭据、私密历史或完整系统提示词放进正文。
2. 先生成请求 ID（例如 `req-<时间>-<随机>`）并记下来，再执行：

   ```sh
   python3 -I -B "<SKILL_DIR>/scripts/run.py" --client-id ID submit ENGINE --cwd /abs/workspace --prompt-file task.md --request-id REQ --json
   ```

3. 回执里的 `job_id`、`session_id` 和 `last_seq` 要记下来。回执表示任务已可靠受理，不表示已经执行。
4. 未拿到回执时先用 `xbridge --client-id ID status --request-id REQ --json` 查回。确认找不到才用同一请求 ID 和原参数重试。已记录但状态未知时按第 7 节核对。每次独立控制操作也使用新的请求 ID，重试该操作时保持 ID 和参数完全相同。

### 选择发到哪里

- 先确认引擎、工作区和准确的目标 ID。可用 `doctor ENGINE --plan desktop|steer|fork|handoff --json` 查看路径。只在用户指定模型时给新会话加 `--model MODEL_ID`。
- 桌面排队前查看 `doctor codex --plan desktop --json` 中的 `engines.codex.desktop`。若 `status` 为 `incompatible` 或 `unavailable`，告知用户具体缺口，停止提交。自定义启动器的 `unverified` 需要以派送前的实际检查为准。编辑、提至队首或撤回前留意 `controls` 中对应的能力。
- 向已有 Codex 对话追加下一轮，用 `submit codex --native-session THREAD_ID --cwd DIR --route desktop`，加上正文、唯一请求 ID 和 `--json`。桌面持有当前轮时，当前轮的插话和停止交给桌面处理。
- 独立分支用 `submit ENGINE --fork JOB`。Codex 复制到指定轮，AGY 从当前会话分支。跨引擎用 `submit ENGINE --handoff JOB --cwd DIR`，只带所选已完成任务的最终可见回复。先检查内容和授权范围。两者都要提供新任务正文。

## 3. 等待与接回

```sh
python3 -I -B "<SKILL_DIR>/scripts/run.py" --client-id ID watch JOB --after LAST_SEQ --jsonl --timeout 600
```

- 每行一个 JSON，记住最后一条 `event.seq`，下次从它接着看。断开或超时都不影响任务本身。
- 最后一行 `{"type":"end"}` 的 `reason`：`terminal` 表示任务已结束；`unknown` 表示结果未知，按第 7 节处理；`timeout`、`connection_closed`、`service_not_running` 表示只是观察结束，用最后的 seq 重新 watch。
- 不需要实时输出时，用 `xbridge --client-id ID status JOB --json` 轮询 `state`，间隔不短于 10 秒。
- `state` 长时间停在 `opening`、事件里有 `engine.waiting_capacity` 时，是在等原生进程空位（其他任务正在运行），继续等待即可，不要重复提交。
- `native_queued` 表示消息已交给原生队列。等待时间长时检查桌面是否已打开原线程、队列是否暂停。`reconciling` 表示正在核对历史。此时不要补发消息或另起分支。
- `state` 为 `waiting_permission` 时，原生 Agent 在等人回答：`full` 下是它向用户提的问题，`read-only` 下也可能是写入的权限请求。XBridge 不代答：告诉用户 Agent 在问什么（见事件 `permission.requested`），由用户决定是否取消；不处理的话，超时后任务会被取消。

## 4. 读结果

```sh
python3 -I -B "<SKILL_DIR>/scripts/run.py" --client-id ID result JOB --json
```

- 退出码 10 表示任务还没结束，回到第 3 节。
- `text` 是 Agent 的最终回复，`final` 表示是否已到终态，`completeness` 为 `complete` / `partial` / `missing`，`gaps` 列出缺口（例如 `tool_calls_unfinished`、`empty_reply`、`permission_refused_during_turn`）。
- `result` 只是执行回执。向用户汇报前，按用户的原始目标核对内容，并如实带上 `completeness` 和 `gaps`，不要把 `partial` 说成完成。

## 5. 在同一会话继续

```sh
python3 -I -B "<SKILL_DIR>/scripts/run.py" --client-id ID submit ENGINE --resume JOB --prompt-file next.md --request-id REQ2 --json
```

引擎、档案、工作区和访问级别必须与原会话一致。遇到 `binding_mismatch` 时复核目标，不要自动另开会话。同一会话的普通任务按顺序执行。若必须由 XBridge 直接执行，加 `--route direct`。

用以下选项替换上例的 `--resume JOB` 来控制原任务。每条命令保留 `--client-id ID`、独立的 `--request-id` 和 `--json`。

| 意图 | 选项 | 注意 |
|---|---|---|
| 修改等待中的输入 | `--edit JOB --prompt-file F` | 替换该条正文 |
| 提至队首 | `--promote JOB` | 不带正文。只在明确要求插队时用，检查是否影响桌面已有消息 |
| 修正正在执行的任务 | `--steer JOB --prompt-file F` | Codex 加 `--expect-turn TURN_ID`。AGY 返回 written 后继续观察原任务，可能到下一步才采纳 |
| 人工接手空闲会话 | `--release JOB` | 不带正文，等待任务结束再释放 |

控制结果为 `unknown` 时不要改为排队或换新请求 ID。核对原任务事件和原生线程，说明缺口。

## 6. 取消

```sh
python3 -I -B "<SKILL_DIR>/scripts/run.py" --client-id ID cancel JOB --request-id REQ3 --json
```

看回执的 `effect`。`withdrawn` 表示本地撤回。`requested` 表示已受理，继续用 `status` 核实。若返回 `unconfirmed` 和退出码 8，停止指令没有发到桌面。把回执中的线程 ID、轮次 ID 和 `next` 给用户，在原客户端处理。不要重复取消或改发一条“停止”消息。

## 7. 异常处理

| 情况 | 做法 |
|---|---|
| `state` 为 `delivery_unknown` / `outcome_unknown` | **不要重发**。有消息 ID 的 Codex 任务可用 `submit codex --reconcile JOB --request-id REQ --json` 只查原生队列与历史。仍无法确认时告知用户。仅在用户同意放弃后执行 `cancel`。放弃只解除 XBridge 冻结，原生队列里的消息仍可能执行 |
| `hold: service_restarted` | 服务重启过，任务还没发出。用原请求 ID 重跑原来的 `submit` 命令即可放行 |
| `session_frozen` 不为空 | 该会话暂停派送。按 `session_frozen.job_id` 处理对应任务：未知状态按上一行处理；已终态的任务执行 `cancel` 表示已知悉 |
| `not_controller` / `stale_controller` | 会话由别的调用端控制。只有用户明确要求接手时，才加 `--take-control --expect-epoch N`，N 取自 `status` 的 `controller.epoch` |
| `auth_required` | 让用户在终端里用引擎自己的 CLI 登录。XBridge 不代为登录 |
| `request_conflict` | 同一请求 ID 已用于不同内容。确认是不是新任务；是的话换新 ID |
| `storage_failure`、`service_unavailable` | 停止提交，把错误的 `next` 转告用户 |

## 8. 不要做

- 不要为同一件事另外直接启动 `agy`、`codex`，也不要读写 `~/.xbridge` 里的数据库。所有操作都走 `xbridge` 命令。
- 不要在用户没要求时取得控制权、放弃未知任务或加 `--accept-unverified-isolation`。
- 用户要求“只看不改”时，必须加 `--access read-only`。
- 不要把 `watch` 断开、观察超时或 CLI 退出当作任务失败。
