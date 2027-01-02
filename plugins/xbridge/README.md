# XBridge

XBridge 让一个客户端通过统一的本机命令行，无头控制另一个客户端。例如，Claude Code 可以让 AGY 分析项目，再把它的最终回复交给 Codex 复核。主控端退出后，后台服务继续持有原生连接，稍后可以按任务 ID 取回结果。

**先核对当前会话能做什么。** 新开对话、调用子代理或给已有会话发消息，优先使用当前客户端提供的对应工具。需要跨端执行，或当前工具缺少所需的回执和恢复能力时，再用 XBridge。已发送的任务按原 ID 查回，避免在另一个入口重复执行。

## 谁能控制谁

| 客户端 | 主控端 A，发起任务 | 被控端 B，执行任务 |
|---|---|---|
| Claude Code | 通过 XBridge 插件和 Skill 调用 | 未提供 Claude Code 引擎 |
| Codex | 通过 XBridge 插件和 Skill 调用 | `codex`，通过 Codex App Server 执行 |
| Google Antigravity CLI（AGY） | 可用本机 CLI，插件需由 AGY 安装器转换并核对 Skill | `agy`，通过 `agy acp` 执行 |
| ZCode | 未提供专用插件 | 未提供 ZCode 引擎 |

主控端也可以是能运行本机 CLI、访问 XBridge 服务并读取 JSON 的脚本或其他应用。`submit ENGINE` 的 `ENGINE` 填被控端名称，内置值为 `codex` 和 `agy`。例如，Claude Code 调用 `xbridge submit codex …` 时，任务由 Codex 执行。

在 Codex 桌面端，先看对话和子代理工具。Claude Code 的 Agent、AGY 的 Swarm 和 ZCode 的会话控制各有可操作的对象，具体以当前入口、身份和工具权限为准。能派新任务时，仍需单独核实能否继续指定对话或停止当前轮。详见 [Skill 的入口选择](skills/xbridge/SKILL.md#先选入口)。

新委派优先沿用当前模型，思考强度单独选择。核对宿主的角色和默认配置。跨端调用省略 `--model` 时由目标引擎选模型。Codex 直接执行可以从[档案](docs/contract.md#配置)传入思考强度，桌面排队沿用桌面端设置。固定了模型或强度的任务遇到其他客户端持有写锁时会停止派送。

**直接执行**用 `--route direct`，适合需要跟踪进度、回答业务问题、插话、取消或续聊的无头任务。**桌面排队**仅适用于已有的 Codex 持久线程，XBridge 把下一条消息加入原生队列并跟踪结果。当前轮次由桌面客户端控制，需要插话或停止时在桌面端操作。

同一目录可以有多个会话，续聊要核对会话 ID。若 Codex 报 `active writer`，回到持有该线程的客户端操作，或等它释放后再续接。主控端可按任务 ID 查询进度和投递状态。跨引擎交接只传一条完整的最终回复，不包含整段历史。原生登录、模型调用和工具执行仍由被控端负责，XBridge 不提供桌面界面遥控。

## 使用前须知

本文对应 v0.2.0 及之后的源码。[v0.1.0 发布包](https://github.com/BlueSkyXN/XBridge/releases/tag/v0.1.0) 没有 `wait`、`submit --respond` 或内置的 Codex `questions` 档案。使用下文的[无头控制示例](#无头控制)前，先用所选插件的 `wait --help` 和 `submit --help` 核对命令。已有旧服务时，先按[升级步骤](#从旧版升级)切换。

- `doctor` 检查环境，`submit` 派单或控制任务，`status` 查看状态，`wait` 等待一个或多个任务，`watch` 查看事件流，`result` 取回结果，`cancel` 取消任务。
- `doctor ENGINE --plan ACTION` 预览协议路径。Codex 桌面队列依赖实验性 `thread/queue/*`，可能需要在原生客户端打开线程或继续已暂停的队列。投递结果不明确时暂停后续派送，避免重复执行。
- 访问级别默认 `full`，被委派的 Agent 可改文件和执行命令。限制写入时显式使用 `--access read-only`。两个引擎都可能读取工作区外文件，未验证隔离的档案还需要显式允许。桌面队列沿用原生线程设置，不能承接只读任务。
- 需要 AGY 自行批准工具操作时，只在 [`args_by_access.full`](docs/contract.md#配置) 配置免确认参数。用 `doctor agy --plan submit --json` 查看两档启动参数和运行中服务的差异。旧版未提供 `access_flags` 时，不能靠 `full` 判断 AGY 是否收到了免确认参数。
- 在沙箱里运行的调用端（例如 Codex 的只读模式）需要服务在沙箱外启动，并放行状态目录下的 Unix Socket。

## 环境要求

- macOS，Python ≥ 3.11，无第三方依赖。
- 真实引擎需要用户自己安装并登录 `agy` 和/或 `codex`。XBridge 不处理登录。

## 数据与权限

- 提交后，原生引擎可能将任务正文、读取的文件和工具结果发往模型服务，用户配置的插件、MCP 和通知程序也可能参与处理。使用 `--handoff` 前请检查来源任务的最终回复，它会随新任务发给目标引擎。
- XBridge 将任务正文、回复、工作区路径、原生 ID 和工具事件等保存在本机 `~/.xbridge`，供续接和恢复使用。SQLite 内容为明文，同一系统用户下的进程可以访问。请将状态目录放在仓库和同步盘以外。分享诊断信息前，检查数据库、日志和工具输出是否包含敏感内容。
- 用 `--prompt-file` 或标准输入传递正文，避免任务出现在进程参数里。凭据留在引擎自己的登录配置中。

## 使用插件

插件自带 [Skill](skills/xbridge/SKILL.md)、命令行和后台服务代码。两个宿主都通过 `xbridge:xbridge` 发现 Skill，无需全局安装 `xbridge` 或复制文件到个人 Skills 目录。插件加载时不启动服务。

### 从 GitHub 安装

安装插件需要 Git，无需登录 GitHub。按目标宿主选择一组命令，安装后新开会话使用插件。

```sh
# Claude Code
claude plugin marketplace add https://github.com/BlueSkyXN/XBridge.git
claude plugin install xbridge@xbridge-marketplace
claude plugin details xbridge

# Codex
codex plugin marketplace add https://github.com/BlueSkyXN/XBridge.git
codex plugin add xbridge@xbridge-marketplace
codex plugin list --marketplace xbridge-marketplace --json
```

上述命令使用仓库的默认分支。若要使用固定版本，或本机没有 Git，可从 [Releases](https://github.com/BlueSkyXN/XBridge/releases) 下载对应版本的插件包，按下面的方法加载。

### 仅在本次 Claude Code 会话使用

将路径换成单插件包的位置。第一条查看插件清单，第二条启动带插件的会话。

```sh
claude --plugin-dir /path/to/xbridge.zip plugin details xbridge
claude --plugin-dir /path/to/xbridge.zip
```

### 从本地插件市场安装

要在后续会话持续启用时，解压 `xbridge-marketplace.zip`，保留解压出的 `xbridge-marketplace/` 目录。按目标宿主选择一组命令。这会写入该宿主的插件配置。

```sh
# Codex
codex plugin marketplace add /path/to/xbridge-marketplace
codex plugin add xbridge@xbridge-marketplace
codex plugin list --marketplace xbridge-marketplace --json

# Claude Code
claude plugin marketplace add /path/to/xbridge-marketplace
claude plugin install xbridge@xbridge-marketplace
claude plugin details xbridge
```

在加载插件的会话里可以要求「用 XBridge 检查 Codex 桌面排队能力，只做预检」。也可以直接从解压后的目录运行以下命令。该预检只查看本机环境和计划使用的协议，不建会话、不派单。

```sh
python3 -I -B /path/to/xbridge-marketplace/plugins/xbridge/skills/xbridge/scripts/run.py doctor codex --plan desktop --json
```

查看 `engines.codex.desktop`。当 `status` 为 `compatible` 时，本机 Codex CLI 声明了排队和取回结果需要的协议。编辑、调序和撤回分别看 `controls`。实际提交前，XBridge 还会自动核对目标线程、队列和最近一轮历史。检查失败时保留 `delivery=not_sent`，不会改成直接执行。

如果需要在执行中随时插话或停止，创建任务时选择 `--route direct`。已经交给桌面运行的轮次只能在持有该轮的客户端操作。XBridge 会给出具体的线程 ID 和轮次 ID。

### 从源码构建

在仓库根目录执行 `python3 scripts/build_plugin.py`，生成 `dist/xbridge.zip` 和 `dist/xbridge-marketplace.zip`。两个包使用同一份运行代码。单独构建的 Python wheel 只提供开发用 CLI。

维护插件时修改根目录下的源码、清单、文档和 Skill，然后运行 `python3 scripts/build_plugin.py --sync-marketplace` 更新市场清单和 `plugins/xbridge/`。这一目录只放分发文件。CI 会逐个比对它与市场压缩包中的文件。

## 快速开始（开发态）

```sh
export PYTHONPATH="$PWD/src"
export XBRIDGE_CLIENT_ID=my-terminal    # 每个调用端用自己的身份

python3 -m xbridge doctor               # 检查路径、版本和服务状态，不创建会话
python3 -m xbridge doctor agy --handshake   # 启动引擎一次，只发 initialize

python3 -m xbridge submit codex --cwd ./sample --request-id req-001 --prompt-file task.md \
    --access read-only --accept-unverified-isolation --json
python3 -m xbridge status --request-id req-001 --json
python3 -m xbridge watch JOB_ID --after 0 --jsonl
python3 -m xbridge result JOB_ID --json
python3 -m xbridge cancel JOB_ID --request-id req-002 --json
```

在另一个调用端接手同一会话：

```sh
XBRIDGE_CLIENT_ID=other python3 -m xbridge submit codex --resume JOB_ID \
    --take-control --expect-epoch 1 --access read-only --accept-unverified-isolation --prompt-file next.md --json
```

服务由 `submit` / `cancel` 按需启动，空闲后自动退出；也可以用 `xbridge service start|stop|run` 手动管理。状态目录默认是 `~/.xbridge`，可以用 `XBRIDGE_HOME` 改到别处。

## 继续已有工作

以下命令中的 `xbridge` 是插件入口 `python3 -I -B "/path/to/plugin/skills/xbridge/scripts/run.py"` 的简写。将 `A_ID` 换成主控会话的唯一标识，线程、任务和请求 ID 也换成实际值。在同一终端中可以设置 `XBRIDGE_CLIENT_ID` 代替每次指定 `--client-id`。

### 无头控制

例如，让 Claude Code 同时委派两个独立任务。下例允许写入，请在合适的工作区执行。每条命令使用同一个主控会话 ID，两次 `submit` 各返回一个 `job_id`，填入等待命令。需要 Codex 中途提问时可选用 `--profile questions`，续聊沿用该档案。AGY 支持固定选项问答。

```sh
xbridge --client-id A_ID submit codex --profile questions --route direct --cwd /path/to/project --request-id c1 --prompt-file task-c.md --json
xbridge --client-id A_ID submit agy --route direct --cwd /path/to/project --request-id a1 --prompt-file task-a.md --json
xbridge --client-id A_ID wait CODEX_JOB AGY_JOB --all --timeout 600 --json
```

`--all` 等待全部任务结束，`--any` 等首个任务结束。两者都会在需要介入时提前返回。主控端应解析 JSON，退出码 10 可能表示 `input_required`、`blocked`、`timeout` 或 `service_not_running`。退出码 0 表示达到等待条件，仍需对 `ready` 中的每个任务用 `result` 核对 `state`、`completeness` 和正文。

若 `reason=input_required`，查看 `attention` 列出的任务及其 `pending_requests`。只回答 `kind=question` 且 `answerable=true` 的业务问题。先向用户确认需要决策的内容，再把答案写入文件。单题填写选项 ID 或允许的自由文本，多题使用问题 ID 到答案的 JSON 对象。以下假设提问的是 Codex。

```sh
xbridge --client-id A_ID status CODEX_JOB --json
xbridge --client-id A_ID submit codex --respond CODEX_JOB --question-key ASK_KEY --prompt-file answer.txt --request-id c2 --json
xbridge --client-id A_ID wait CODEX_JOB AGY_JOB --all --timeout 600 --json

# 若仍需回答，先处理当前问题。只对进入 ready 的任务读取最终结果。
xbridge --client-id A_ID result CODEX_JOB --json
xbridge --client-id A_ID result AGY_JOB --json
```

若引擎只在最终文本里提问，本轮已结束，用 `--resume` 在原会话发下一轮，保留原档案和访问级别。以下命令延续上面的 Codex 任务。

```sh
xbridge --client-id A_ID submit codex --resume CODEX_JOB --profile questions --route direct --request-id c3 --prompt-file next.md --json
```

若服务退出，先运行 `xbridge service start` 再查原任务。查询和等待只读已有记录，不会自行启动服务。返回原因与重试规则见 [CLI 契约](docs/contract.md#wait)。

### 桌面协同与会话操作

```sh
# 把下一轮交给已打开的原生 Codex 线程
xbridge submit codex --native-session THREAD_ID --cwd /path/to/project --route desktop \
    --request-id next-1 --prompt-file next.md --json

# 修改仍在队列中的消息，或将它提到队首
xbridge submit codex --edit JOB_ID --request-id edit-1 --prompt-file revised.md --json
xbridge submit codex --promote JOB_ID --request-id first-1 --json

# 只对 XBridge 直接持有的活动轮插话
xbridge submit codex --steer JOB_ID --expect-turn TURN_ID --request-id steer-1 --prompt-file correction.md --json

# 从已完成的 Codex 任务分支
xbridge submit codex --fork JOB_ID --request-id fork-1 --prompt-file alternative.md --json

# 核对 AGY 的完整回复后，交给新的 Codex 会话复核。接下来等待新返回的 job_id。
xbridge --client-id A_ID submit codex --handoff AGY_JOB --route direct --cwd /path/to/project \
    --request-id review-1 --prompt-file review.md --json
```

## 从旧版升级

Claude Code 和 Codex 默认共用 `~/.xbridge` 下的服务和状态库。**v0.1.0、v0.2.0 和当前源码都使用状态库 v2**，旧版仍能启动服务并写入同一个库。v0.2.0 起程序版本字段显示 `0.2.0`。v0.1.0 发布包和 v0.2.0 之前的开发快照都显示 `0.1.0`，两者只能靠 `wait --help` 区分。

若 Codex 任务在旧版 XBridge 中断连且仍待核对，首次 `--reconcile` 前先用 `xbridge result JOB --json` 记下 `attempt_id`、原生线程和轮次 ID 及当时的 `gaps`。重查会更新缺口。用 `xbridge watch JOB --no-follow --jsonl` 回看同次断连前的 `functionCallOutput`。

若本地只有类型和 ID，原生同轮历史又缺少该条目或也只剩类型和 ID，就无法区分委派和普通工具回执。此时结果仍可能显示 `complete` 并交接成功。主控端应保留正文并先提示用户核实来源，不自行交接或重新派单。详见[结果核对规则](docs/contract.md#result)。

1. 暂停两个宿主的新提交，用原版本 `xbridge status --all` 检查任务。待活动任务和队列处理完后执行 `xbridge service stop`。若返回 `session_busy`，先处理剩余任务，避免强停。
2. 将共用状态目录的插件和 CLI 一起切换到同一套代码，重新打开宿主会话。确认 `xbridge wait --help` 能显示用法，`xbridge submit --help` 列出了 `--respond`，再用新版 `xbridge service start` 启动服务。
3. 用 `xbridge doctor --json` 检查服务和 `store.schema_version`。同样显示 `0.2.0` 的旧服务可能缺少派送检查。新 CLI 此时会拒绝提交并返回 `service_unavailable`。先按原请求 ID 核对已有任务，再按上面步骤切换。若本地帮助里有 `wait`，执行时却返回 `unknown operation 'wait'`，也要检查旧宿主是否又启动了旧服务。

升级保留已结算的结果及其完整性标记。旧版可能把 Codex 进度消息、同轮混入其他任务的回答或 AGY 空白回复记为 `complete`，这些记录仍可能通过 `--handoff`。交接旧任务前，请用 `xbridge result JOB --json` 核对正文。若同一轮还有其他输入，请先回到原生线程确认回答归属。旧版通过 `--reconcile` 找回的结果还可能缺少问答取消或审批拒绝记录，请用 `xbridge watch JOB --no-follow` 核对原事件。

只有更早的 v1 状态库才涉及 v1 → v2 迁移。服务首次以写入方式打开时，在事务中增加协作字段。仅支持 v1 的运行时无法写入 v2。迁移失败时保留原状态目录，排除故障后再启动。

## 测试

```sh
python3 -m unittest discover -s tests -t .
```

测试只使用 `tests/sims/engine_sim.py` 模拟引擎和临时目录，不需要登录，也不消耗模型额度。服务、CLI 和模拟器都以独立进程运行，经真实管道通信；崩溃窗口通过服务进程的 `XBRIDGE_FAULTS` 注入（见 `src/xbridge/faults.py`）。设置 `XBRIDGE_KEEP_TEST_HOME=1` 可保留测试状态目录。

## 文档

- [docs/design.md](docs/design.md)：设计说明，包括所有权、状态模型、派送检查点、控制权、恢复规则和两个适配器。
- [docs/contract.md](docs/contract.md)：命令、JSON 结构、错误与退出码、事件类型和配置项。

## 许可证

XBridge 采用 [MIT 许可证](LICENSE)，适用于所有发布版本和源码。v0.2.0 起的插件压缩包内含 `LICENSE`，v0.1.0 的压缩包不含该文件，许可证作为发布页的单独附件提供。分发软件副本或其重要部分时，请一并保留版权和许可声明。
