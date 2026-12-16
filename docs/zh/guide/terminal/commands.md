# 命令参考

斜杠命令、`@` 资源引用以及 `zettcode` 命令行参考。

在输入框键入 `/` 打开命令菜单，输入字符即时过滤，按 `Enter` 或 `Tab` 填入高亮项。只有已注册的名字才是命令 —— `/var/log/syslog`、`/tmp is full` 等文本会作为普通消息发给模型。

首个参数固定的命令在键入空格后会自动列出可选项（如 `/config `、`/theme `、`/model `）。按 `Enter` 可直接执行高亮项，无需再打开选择器。

## 斜杠命令

| 命令 | 作用 | 示例 |
| --- | --- | --- |
| `/help` | 列出命令和快捷键。 | `/help` |
| `/inbox` | 在[操作员收件箱](/zh/guide/terminal/approvals#operator-inbox)中查看本地便笺，处理 daemon 实时提问与工具审批。 | `/inbox` |
| `/new` | 开启新会话；当前会话保留在磁盘上。 | `/new` |
| `/clear` | 清空可见对话区，不切换当前会话。 | `/clear` |
| `/resume` | 打开会话选择器，或按 id 直接恢复会话。 | `/resume 01a10b75` |
| `/continue` | 继续当前会话中被中断的请求。见[下文](#continue)。 | `/continue` |
| `/fork` | 将当前有效对话复制到新会话并切换过去。 | `/fork` |
| `/rewind` | 选择历史用户提问重新编辑，同时保留所有分支。见[下文](#rewind)。 | `/rewind` |
| `/model` | 切换后续请求使用的模型（包含插件提供的模型）。 | `/model DeepSeek Pro` |
| `/config` | 无需编辑 `config.toml`，直接增删查改模型配置。 | `/config add --model gpt-4o --token sk-… --url …` |
| `/effort` | 设置后续请求的推理强度。 | `/effort high` |
| `/permission` | 设置 shell 审批级别（`deny`、`ask`、`safe`、`full`）。 | `/permission safe` |
| `/plugins` | 启用或禁用插件（下次启动生效）。 | `/plugins disable recap` |
| `/harness` | 终端里打开 harness、工具和文件的面板；聊天里是同一条命令的状态和 `gen` / `reset` / `use` / `save` / `fork` 几个词。`gen` 最多接收 4000 个字符（行内显示前 120 个）。 | `/harness gen 一个列出 TODO 的工具` |
| `/btw` | 发起旁路提问，不进入后续对话上下文。 | `/btw 这里的幂等是什么意思？` |
| `/code-review` | 委派后台评审者审查未提交改动。 | `/code-review 检查错误处理` |
| `/daemon`（`/bgagent`） | 将任务委派给[后台 daemon](/zh/guide/multi-agent/daemons)。 | `/daemon 实现缓存并补测试` |
| `/swarm` | 创建[任务群](/zh/guide/multi-agent/swarm)，最多派发给四个后台智能体并汇总结果。 | `/swarm 评审网关改动的回归风险` |
| `/bash` | 在工作区打开全屏本地 shell。见[下文](#bash)。 | `/bash git status` |
| `/theme` | 切换配色方案（菜单内实时预览）。 | `/theme nord` |
| `/pet` | 选择对话区上方的陪伴宠物。 | `/pet whale` |
| `/context` | 查看上下文窗口占用、构成明细、会话目录和数据文件。 | `/context` |
| `/usage` | 查看当前项目各会话的 token 与费用消耗。 | `/usage` |
| `/hub` | 查看在线会话、daemon 与消息关系（聊天模式以文档形式呈现）。 | `/hub` |
| `/compact` | 立即压缩对话上下文，无需等待自动触发阈值。 | `/compact` |
| `/statusline` | 开关头部和状态行中的具名字段。 | `/statusline hide ctx` |
| `/title` | 设置会话标题；不带参数时打印当前标题。 | `/title users endpoint` |
| `/export` | 将当前会话导出为独立 HTML 文件。 | `/export review.html` |
| `/quit`、`/exit` | 退出并打印恢复该会话的 `zettcode resume` 命令。 | `/quit` |

命令按注册顺序排列：外壳内置、智能体、以及[插件](/zh/guide/extend/plugins)。插件不能覆盖内置命令名。

### 请求运行期间的命令行为

| 行为 | 命令 |
| --- | --- |
| 立即执行 | `/help`、`/plugins`、`/context`、`/usage`、`/theme`、`/bash`、`/title`、`/permission`、`/effort`、`/model`、`/quit`、`/config list`、`/btw`（同时只能运行一个旁问） |
| 排队等待当前轮次结束 | `/daemon`（`/bgagent`）、`/swarm`、`/compact`、`/export`、`/recap` |
| 询问 **Follow up** 或 **Steer** | `/code-review`（当前轮次不支持 steering 时自动降级为 follow-up） |
| 拒绝执行（返回 `busy`） | `/new`、`/clear`、`/resume`、`/fork`、`/rewind`、`/continue`、会修改配置的 `/config` 子命令 |

## 回退对话 {#rewind}

`/rewind` 按文件时间顺序列出**用户提问**（早在上、新在下，最新项标为 `latest`），默认选中已加载的最新提问。不接受参数。

- **按需加载**：打开前最多预读三页，随后在后台分批补齐至满屏或历史末尾。使用方向键导航会暂停自动补齐；在最早的已加载项上按 `↑` 可按需加载更早历史（即使其中仅含助手或工具记录）。
- **展示规则**：每行显示提问距今时间（如 `5m ago · preview`，缺失时间戳显示 `—`），宽度充足时附带本地日期时间。系统指令、智能体配置、助手/工具消息及旁路消息（`/btw`、recap）不显示。面板不标示当前活动分支；旧分支及压缩前的用户提问仍可选中。
- **确认与取消**：按 `Enter` 回退到所选提问**之前**，并将原文本放回输入框编辑。已有草稿和排队中的 follow-up 会保留，图片不会恢复；不安全的工具批次边界会被拒绝。按 `Esc` 取消且不做改动。
- **持久化**：保持原会话 id，所有旧分支仍留在磁盘上。回退位置在发出下一条消息前重启依然保留。压缩摘要仅在边界属于所选分支时生效。

`/rewind` 仅修改对话上下文，**不会撤销文件修改或 shell 命令**。操作前请先停止运行中的请求；被其他进程锁定的会话无法回退。如需按精确节点 id 回退或回退到空起点，请使用 [SDK](/zh/sdk/)。

## 继续被打断的请求 {#continue}

`/continue` 使用下一轮的模型与推理强度续跑当前会话中未完成的请求，并在执行前说明操作方式：

| 请求结束方式 | `/continue` 的处理 |
| --- | --- |
| 尚未回复即停止/失败，或工具已全部跑完 | 原样重新请求模型，不附加额外内容。 |
| 工具执行中途被中断 | 告知模型哪些工具被中断并交由其决策；工具绝不自动重跑。 |
| 服务商截断回复或触发输出上限 | 请求模型继续输出该回复。 |
| 服务商暂停了当前轮次 | 将轮次交还给服务商继续。 |
| 已完成、被拒答或上下文窗口已满 | 不执行并说明原因（窗口已满需先 `/compact` 或 `/new`）。 |

## 自我压缩 {#self-compaction}

开启自我压缩后，模型会在判定早期细节不再需要时主动压缩自身上下文。默认开启（`config.toml` 中 `[compaction] self`），可在 `/plugins` 中通过 `self-compaction` 开关控制，开启时状态行末尾显示 `self-compact`。详见[上下文与用量](/zh/guide/config/context-and-usage)。

## Shell 面板 {#bash}

`/bash` 在工作区打开全屏本地 shell，`/bash <命令>` 打开后立即执行该命令。命令直接以你的账号权限运行、不触发审批、模型不可见，关闭面板后输出即丢弃。模型运行期间也可以打开 `/bash`。

| 按键 | 作用 |
| --- | --- |
| <kbd>Enter</kbd> | 执行命令。 |
| <kbd>Tab</kbd>、<kbd>Shift</kbd>+<kbd>Tab</kbd> | 补全光标处的词；再次按下切换下一个候选。 |
| <kbd>↑</kbd> <kbd>↓</kbd>、<kbd>Ctrl</kbd>+<kbd>R</kbd> | 浏览或搜索历史命令。 |
| <kbd>Ctrl</kbd>+<kbd>C</kbd>、<kbd>Esc</kbd> | 中断运行中的命令；空闲时关闭面板。 |

每条命令在默认 shell 的独立子进程中执行，标准输入关闭（交互式提问会收到 EOF）。单独的 `cd` 会延续到下一条命令；`fish` 启动时不加载用户配置。历史记录合并自 bash、zsh、fish 和 PowerShell，在此输入的命令保存于 `~/.zettcode/command_history`。

## Token 用量 {#usage}

`/usage` 全屏展示当前项目所有会话的消耗统计，包含按模型、按会话和按天日历三个视图。字段说明及与状态行数据的差异见[上下文与用量](/zh/guide/config/context-and-usage)。

## `@` 引用

键入 `@` 可在消息中引用工作区文件、[技能](/zh/guide/extend/skills-and-mcp)或其他运行中的[会话](/zh/guide/multi-agent/messaging)：

```text
@packages/zettcode/src/zettcode/cli.py 这个文件是做什么的？
```

菜单会列出匹配项（文件附带大小）。文件引用只发送路径，由模型自行按需读取，避免浪费上下文；目录引用会引导模型检索该目录。原始 `@路径` 草稿会原样存入历史，按一次 `Backspace` 可删除整个引用块。

## `zettcode` 命令行

运行 `zettcode --help` 查看全部参数与子命令。

### 顶层参数

| 参数 | 作用 |
| --- | --- |
| `-v`、`-V`、`--version` | 打印 ZettCode、`zett-agent` 与 Python 版本并退出。 |
| `-w`、`--workspace DIR` | 指定工作目录（默认为当前目录）。 |
| `-r`、`--resume SESSION` | 恢复已保存的会话，而不是新建会话。 |
| `--full`、`--auto`、`--yolo` | 以 `/permission full` 启动（无沙箱、免询问执行 shell）。 |
| `--dry-run` | 执行启动流程、渲染一帧后退出（用于启动性能分析）。 |

### 子命令

| 子命令 | 作用 |
| --- | --- |
| `resume SESSION` | 等同于 `--resume`；`-w DIR` 可放在前后任意位置。 |
| `update`、`upgrade` | 安装最新版本并退出。见 [FAQ](/zh/guide/faq)。 |
| `doctor` | 向配置的每个模型发送短探测并报告延迟或错误。任一模型失败则退出 `1`。 |
| `prompt` | 非交互式发送单条提示词、输出回答并退出。见[下文](#zettcode-prompt)。 |
| `daemon` | 启动、列举、查看日志、停止或终止[后台智能体](/zh/guide/multi-agent/daemons)。 |
| `broker` | 运行本地[会话 broker](/zh/guide/multi-agent/messaging)。 |
| `gateway` | 启动[Web 网关](/zh/guide/multi-agent/gateway)。 |
| `plugin` | 安装、卸载、启用或禁用[插件](/zh/guide/extend/plugins)。 |

## `zettcode prompt` {#zettcode-prompt}

用于在脚本或管道中发送单条提示词，向标准输出打印回答后退出。不指定 `-m` 和 `-s` 时默认使用配置中的第一个模型并新建会话。

```bash
zettcode prompt "说明这个仓库是做什么的"
git diff | zettcode prompt "评审这次改动"
zettcode prompt -m "Claude Sonnet" -s 01a10b75 "测试呢？"
zettcode prompt --continue -s 01a10b75
```

| 选项 | 作用 |
| --- | --- |
| `PROMPT` | 提示词文本。省略或传入 `-` 则从标准输入读取。 |
| `-m`、`--model NAME` | 模型名称（与 `/model` 列表一致）。 |
| `-s`、`--session ID` | 续接已保存的会话。 |
| `-c`、`--continue` | 继续被中断的请求（等同 [`/continue`](#continue)）。需配合 `-s`，不传提示词。 |
| `-e`、`--effort LEVEL` | 推理强度级别。 |
| `-w`、`--workspace DIR` | 工作目录。 |

标准输出仅包含模型回答；工具调用与 `session: <id>` 输出到标准错误。由于非交互模式无人响应审批，shell 权限固定为 `auto`（免询问执行命令）——请仅在受信任的工作区使用。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功。 |
| `1` | 运行失败或提前中断（或 `doctor` 中有模型探测失败）。 |
| `2` | 命令行参数无效。 |
| `3` | `--continue` 未找到可继续的请求。 |
