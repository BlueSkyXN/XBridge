# XBridge

XBridge 是一个供 Claude Code 和 Codex 使用的本地插件。它可以把任务交给 AGY 或 Codex，退出后再接回进度，也可以把下一条消息加入已有的 Codex 桌面对话。

直接执行时，XBridge 持有原生连接，支持实时观察、插话和取消。桌面协同时，原生客户端执行任务，XBridge 通过消息 ID 和轮次 ID 找回结果。投递结果不明确时暂停后续派送，避免重复执行。

## 当前状态

- 已实现六个命令（`doctor`、`submit`、`status`、`watch`、`result`、`cancel`），以及 ACP 与 Codex App Server 两个适配器、SQLite 持久化、控制权、排队、取消、崩溃恢复和资源回收。
- `submit` 支持模型选择、排队、编辑、提至队首、运行中插话、分支和跨引擎交接。用 `doctor ENGINE --plan ACTION` 查看协议路径。
- Codex 桌面队列依赖实验性 `thread/queue/*`。已有线程必须已持久化，可能需要在原生客户端打开线程或继续已暂停的队列。已开始执行的桌面轮次请在桌面端插话或停止。
- 访问级别默认 `full`，被委派的 Agent 可改文件和执行命令。限制写入时显式使用 `--access read-only`。两个引擎都可能读取工作区外文件，未验证隔离的档案还需要显式允许。桌面队列沿用原生线程设置，不能承接只读任务。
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

python3 -m xbridge doctor               # 只读检查，不启动引擎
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

以下命令中的 `xbridge` 是插件入口 `python3 -I -B "/path/to/plugin/skills/xbridge/scripts/run.py"` 的简写。每个示例都是独立操作，请设置唯一的 `XBRIDGE_CLIENT_ID`，换成实际的线程、任务和请求 ID。

```sh
# 把下一轮交给已打开的原生 Codex 线程
xbridge submit codex --native-session THREAD_ID --cwd /path/to/project --route desktop \
    --request-id next-1 --prompt-file next.md --json

# 修改仍在队列中的消息，或将它提到队首
xbridge submit codex --edit JOB_ID --request-id edit-1 --prompt-file revised.md --json
xbridge submit codex --promote JOB_ID --request-id first-1 --json

# 只对 XBridge 直接持有的活动轮插话
xbridge submit codex --steer JOB_ID --expect-turn TURN_ID --request-id steer-1 --prompt-file correction.md --json

# 从完成的任务分支，或把最终回复交给另一个引擎
xbridge submit codex --fork JOB_ID --request-id fork-1 --prompt-file alternative.md --json
xbridge submit agy --handoff JOB_ID --cwd /path/to/project --request-id review-1 --prompt-file review.md --json
```

## 从旧版升级

两个宿主默认共用同一用户的 `~/.xbridge`。先用原版本 `xbridge status --all` 检查活动任务，待工作结束后执行 `xbridge service stop`。服务繁忙时保留原版本运行，避免强停。更新插件后先用 `doctor` 检查环境。新版服务首次打开状态库会在事务中为 v1 增加协作字段并更新到 v2。旧版无法写入新版状态库，升级后应使用兼容 v2 的运行时。迁移失败时保留原状态目录，排除故障再启动。

## 测试

```sh
python3 -m unittest discover -s tests -t .
```

测试只使用 `tests/sims/engine_sim.py` 模拟引擎和临时目录，不需要登录，也不消耗模型额度。服务、CLI 和模拟器都以独立进程运行，经真实管道通信；崩溃窗口通过服务进程的 `XBRIDGE_FAULTS` 注入（见 `src/xbridge/faults.py`）。设置 `XBRIDGE_KEEP_TEST_HOME=1` 可保留测试状态目录。

## 文档

- [docs/design.md](docs/design.md)：设计说明，包括所有权、状态模型、派送检查点、控制权、恢复规则和两个适配器。
- [docs/contract.md](docs/contract.md)：命令、JSON 结构、错误与退出码、事件类型和配置项。

## 许可证

XBridge 采用 [MIT 许可证](LICENSE)，适用于 v0.1.0 和当前源码。分发软件副本或其重要部分时，请一并保留版权和许可声明。
