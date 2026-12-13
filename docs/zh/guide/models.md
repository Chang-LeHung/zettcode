# 模型与上下文

ZettCode 能对接任何 OpenAI 兼容的接入点：云上的 API、聚了多家 provider 的网关，或者跑在你自己机器上的模型。
某一项写了 `anthropic = true`，就走 Anthropic 的 Messages API。需要填什么在
[配置参考](/zh/guide/config#models)。

## 切换

`/model` 在对话之上打开选择面板。`Enter` 选的是**之后**的请求 —— 正在跑的那次不受影响 —— 头部立刻显示新名字。
`/model DeepSeek Pro` 也行，显示名和模型 id 都能匹配，适合你已经清楚要哪个的时候。

![`/model` 选择页：DeepSeek Pro 标为当前，下面依次是 Claude Sonnet 4.5、GPT-5 和本地 Qwen3 Coder，每行都写了来源和所讲的 API](/screens/models.svg)

每行开头写模型来自哪里：`file`，或者插件提供的 `plugin <host>`。敲 `/model ` 后的补全菜单里，每个名字旁边也带着
同样的来源和协议。`zettcode[models]` 这个 extra 为环境里的每个厂商 key 提供一个官方模型；见
[插件](/zh/guide/plugins#official-models)。它们不在配置文件里：插件描述 host，runtime 在构建时从插件指定的
环境变量里读一次 token。某行写着 `needs $ACME_API_KEY`，说明当时那个变量没设：导出它，再重启会话。`/config`
只列出文件里的模型。

`/new` 打开尚未绑定 harness 的会话。发第一条消息前，可以执行 `/model` 打开选择面板，也可以在 `/model` 后敲一个空格，
用 `Enter` 选中补全项。两个菜单都会标明每个模型用哪个 harness。在终端里第一次打开任一菜单时，ZettCode 会向
Claude Code 查询当前工作区的可选模型，不会发送消息。如果 Claude Code 报告了实际使用的模型，菜单就显示它，
并在别名不同时一并标出。这里选的是会话主模型，不会设置 Claude Code 用于生成标题等内部工作的模型。
ZettCode 保存的是选中的 ID（可能是别名），不是查询时看到的映射；如果在 Claude Code 中改了别名配置，实际指向的模型可能变化。
查询还没完成或失败时，**Sonnet**、**Opus** 和 **Haiku** 会标为备用别名（`fallback alias`）。查询失败后，不带参数执行 `/model` 可重试。
如果第一条消息还没发出，选中的备用别名就不再可选，用 `/model` 重新选一次。想直接选，可以带上 harness 前缀，
例如 `/model claude-code:opus`。不带前缀的 `/model opus` 仍然指名为 `opus` 的 ZettCode 模型（如果配了这一项）。

发出第一条消息后，harness 就固定了。Claude Code 会话里，两个菜单都只显示当前模型，再选一次也不会改变会话。
Claude Code 只接收文本。要换模型或 harness，用 `/new` 开一个新会话；要切到另一个已保存的会话，用 `/resume`。
在交互式终端里，Claude Code 沿用自己的工具集和权限。ZettCode 可以在各自的面板里展示
[`AskUserQuestion` 提问](./interface#claude-code-questions)和受支持的[工具、shell 命令或工作区文件审批请求](./interface#external-harness-approvals)（包括带有 `Subagent: <tool>` 归属标识的子代理内部请求）。

### 在终端中使用 Codex {#use-codex-in-the-terminal}

先运行 `/new`，再用 `/model` 选择 **Codex** 下的模型。菜单向随 ZettCode 安装的 Codex App Server
查询实际可选模型，不发送消息。也可以输入带前缀的模型 ID，例如 `/model codex:gpt-6.2-sol`，前提是菜单列出了该模型。
ZettCode 沿用本机的 Codex 供应商配置，不使用 ZettCode 原生模型的 token。可以登录 ChatGPT，也可以在 Codex 中配置
不要求 ChatGPT 登录（`requires_openai_auth = false`）的 Responses API 供应商。ZettCode 不会执行 `codex login`，
也不以 `codex login status` 的结果判断能否对话；是否可用取决于所选供应商能否完成 App Server 的对话轮次。
如果查不到模型，请检查 Codex 配置，再打开 `/model` 重试。

Codex 只接收文本。在受支持的 POSIX 主机上，新终端会话默认使用 **workspace-write**，其他平台默认只读。两者都使用 **Default** 协作模式。
在 workspace-write 模式下，正常写入工作区不需要审批。只读模式也可以读取沙箱允许访问的工作区外文件。
发送第一条消息之前，可以分别设置沙箱和协作模式：

- `/codex workspace-write` 只在受支持的 POSIX 主机上可用（Windows 保持只读，因为 Codex 的 Windows 沙箱需要额外的平台配置），允许写入工作区。遇到支持审批的命令，终端会在当前会话里显示完整命令和工作目录。
  可以选择 **Deny** 拒绝，也可以选择 **Allow once**，让这条命令在常规沙箱之外运行一次；这不会授予 Full 权限，也不会保存审批规则。
- `/codex plan` 进入 Plan 模式。Codex 的问题出现在当前会话的面板里：要么答完所有问题，要么按 Esc 拒绝整组。Plan 不改变沙箱权限。

首轮之前，可以用 `/codex read-only` 切换到只读，或用 `/codex default` 退出 Plan 模式。`/codex` 显示当前设置。恢复会话时会保留这两项；要改设置，用 `/new`。
前台审批和提问不经过 `/inbox`，原生 shell 权限和守护进程设置也不适用。沙箱内禁止联网。ZettCode 会停用已有的 MCP 服务以及缺少单次审批回调的 Codex 原生扩展（hooks、plugins、apps、browser/computer use、multi-agent 与 Default 模式提问），
但不修改 Codex 配置；无法确认这些限制已生效就拒绝开启会话。如果无法安全开启 workspace-write（例如发现了已有的 Codex 命令执行规则），
ZettCode 会说明原因，不会发送消息，也不会自动切换到只读。首次开启失败后，直接运行 `/codex read-only`，原消息就会回到输入框，再按回车发送。
请勿在会话开启时修改 Codex 配置。
面板打开时，Esc 或 Ctrl-C 会拒绝当前请求；没有面板时会请求中断轮次，但不会撤销已经完成的动作。

### 在终端中使用 Antigravity CLI {#use-antigravity-cli-in-the-terminal}

在 macOS 或 Linux 上安装 Antigravity CLI 1.5.30，用 `agy` 自己的方式登录，并让 `PATH` 找得到 `agy`，
或把它安装到 `~/.local/bin/agy`。先运行 `/new`，再从 `/model` 里选择 **Antigravity CLI (Auto)** 下的模型。
菜单向 AGY 查询模型列表，不发送消息。查询会新建再关闭一个供应商会话，可能在 AGY 历史中留下一条空会话。
ZettCode 不会替你登录，也不会把 ZettCode 的模型 token 交给 AGY。

**Auto 是 AGY 的权限模式，不是 ZettCode 的 shell 沙箱。** AGY 使用自己的配置和登录状态，可以不经 ZettCode 询问就运行工具。
若 AGY 请求审批，终端会打开一个面板，提供 **Deny** 和 **Allow once**。面板显示 AGY 实际报告的内容；命令的实际工作目录、
是否在沙箱内等信息可能没有报告。报告不足以判断时，不要选 Allow once。原生结构化提问也在当前终端打开面板。
前台面板不会同时出现在 `/inbox`；只有 [AGY 守护进程](./daemons#run-an-antigravity-cli-daemon) 才在那里提问或请求审批。

AGY 只接收文本。broker 已连接时，AGY 可以通过 ZettCode 消息工具与别的会话收发普通文本，但不会拿到 broker 的凭据。
轮次运行时可按 Esc 或 Ctrl-C 请求中断，这不会撤销已经发生的动作。

### 恢复已保存的会话

`/resume` 列出当前工作区的原生会话和交互式外部会话，外部会话一栏会标出 harness 和模型名称。列表不包含外部守护进程的会话。
选中一行，或把完整的本地会话 ID 传给 `/resume`。也可以从终端运行 `zettcode --resume SESSION -w DIR`
（或 `zettcode resume SESSION -w DIR`），打开该工作区里这两种已保存的交互式会话。命令行必须带 ID；想浏览列表，
在 ZettCode 里用 `/resume`。退出时，终端会打印一条命令，下次可以用它重新打开这个已保存的会话。

重新打开外部会话时，先显示最近的 200 条记录，无需启动 Claude Code。到达对话顶部后，再向上滚动或按 Page Up，
就能加载上一页；加载过的记录会留在当前视图里。下一条消息会沿用保存的 harness、模型和供应商的恢复句柄；
如果适配器或供应商的会话不可用，发送会失败，不会改走原生会话。

每个模型有自己的 token、接入点和窗口，所以在本地服务和云服务之间切换只要按一个键，不用改配置再重启。

例如按[双模型配置](/zh/guide/config#配置多个模型)加好 `DeepSeek Pro` 和 `DeepSeek Flash`，再试：

```text
/model DeepSeek Pro
先解释这个模块的设计取舍，再动手改。
/model DeepSeek Flash
看这张截图，说明这条错误信息是什么意思。
```

截图请求要真的附上图片，模型也要配了 `multimodal = true`；切换模型不会替你附图。切换时对话不变，想从空白
开始用 `/new`。

## 推理强度

`/effort` 决定模型回答前愿意想多久：

![`/effort` 面板：八个档位排在一根滑轨上，旋钮在 medium，下面是这个档位的意思](/screens/effort.svg)

| 档位 | 适合什么 |
| --- | --- |
| `off` | 请求不做刻意思考，实际取决于接入点支持。 |
| `minimal` | 一点点思考，最快。 |
| `low` | 小改动时的快速回答。 |
| `medium` | 默认的平衡点。 |
| `high` | 难题多想一些。 |
| `xhigh` | 难题上长时间思考。 |
| `max` | provider 能接受的最高预算。 |
| `ultra` | 请求最高档位，是否可用取决于接入点。 |

这个选择对之后的请求生效，并且随会话记录下来：恢复那个会话就把档位放回去。它不是 `config.toml` 里的设置
—— 新会话从配置的 `reasoning_effort` 开始。例如：

```text
/effort low
解释这个正则表达式匹配什么。
/effort high
检查这段加锁代码会不会死锁或竞争，先不要改。
```

实际预算由接入点决定。不是所有接入点都支持所有档位，网关可能直接拒绝不支持的值，而不是替它映射。DeepSeek
当前的映射见 [Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode)。在这个客户端里，Chat
Completions 配 `/effort off` 只是不发 `reasoning_effort`，不会去发 DeepSeek 单独的 `thinking` 开关，所以它
不保证关掉一个默认就开着思考的 provider。

### 外部 harness

选好 Codex 模型后，运行 `/effort`。档位来自 Codex App Server 中当前模型和供应商的目录，不是上面的原生档位列表。
AGY 也支持 `/effort`，档位以 AGY 为所选模型返回的选项为准。新 AGY 会话打开选择面板时，就会绑定模型并打开厂商会话，
但不会发送消息；第一轮会沿用这个会话。
如果外部 harness 无法确认确切档位，就不显示选择面板。Claude Code 虽有档位目录，但 ZettCode 目前无法在不向模型的
对话上下文加入额外命令的情况下确认并设置档位。

第一条消息之前和两轮之间都可以改。第一条消息前确认档位，会保存当前模型和 harness，但不会发送消息。之后再改，
仍在原会话里继续，不会重跑以前的回答。`/resume` 会保留已选的档位；如果厂商已不接受它，下一条消息不会发出。
这时重新打开 `/effort`，选一档仍然支持的。轮次进行中不能改，等它结束再选。

## 原生会话恢复什么 {#what-a-session-restores}

会话记着它上次用的模型和推理档位。恢复它 —— `/resume`、`/fork` 或 `zettcode -r` —— 两样都放回去，并在对话里
说明。

- 只用 `/model` 切换不记录；在那个模型上跑一轮才记。`/btw` 旁路提问不记录。
- 没有记录的会话，保持你打开它时选中的模型。
- 记录的模型已不在配置里，或者两个条目重名，ZettCode 留在当前模型并说明。
- 当前模型不接受的档位，挪到最接近它接受的那一档；会话自己的记录不变。
- daemon 的 `--effort` 只作用于那个进程，不写进会话。

## 上下文窗口

每个模型一次能读多少是有限的，ZettCode 把请求保持在窗口之内：状态行里的 `ctx 34.0%` 是它有多满，`/context` 是
完整的图景，请求在溢出之前就按窗口的 `compact_percent` 压缩。窗口和触发线的设置见
[配置参考](/zh/guide/config#models)。

`/context` 上每个数字的含义、token 去了哪里、压缩的代价，以及怎么让请求保持小，都在
[上下文窗口](/zh/guide/context)。这里有两件事值得记住：

- 状态行的 `ctx` 是请求占**窗口**的比例；`/context` 的一行是某个来源占**请求**的比例。分母不同，一行可能占前者
  60%、占后者 30%。
- `compact_percent` 是窗口的一部分，不是剩下的那部分：设为 80% 时，200,000 的窗口到 160,000 就压缩。

## 读懂状态行 {#读懂状态行}

`↑18.4k ↓900 · 71.2% cached · 74 tok/s · ctx 12.3%` —— 依次是：发出的 token、生成的 token、输入里由 provider
缓存提供的比例、每秒生成的 token，以及最新一次请求时窗口有多满。输入输出总量在整个会话内累加；上下文占用是
快照，不是累加出来的百分比。

| 字段 | 怎么读 |
| --- | --- |
| `↑` / `↓` | provider 上报的累计输入和输出 token。历史上下文每发一次都算一次输入。 |
| `cached` | 累计命中输入的 token ÷ 累计输入 token。100,000 里命中 60,000 就是 `60.0%`。provider 没报告缓存读取时不显示——那和未命中不是一回事。 |
| `tok/s` | 输出 token 除以从第一个 token 到回复结束的时间；不含等第一个 token 的时间，也不含工具、审批和阅读答案的时间。随第一个 token 到达的 token 也算进去，所以数字略偏高。 |
| `ctx` | 最新一次上下文占用相对于所选模型配置窗口的比例。provider 不上报输入 token 时，改用它最后上报的数加上此后追加的内容来测。 |

不上报缓存命中的接入点，在这里给不出有意义的命中率。这些数字不是账单，实际收费看 provider 的控制台。

缓存这一项值得弄明白，时间和钱都花在这里。provider 缓存的是请求的**前缀**：一次请求的开头和上一次逐字节相同，
那一段就更便宜、更快。所以系统提示只写日期不写时间、项目指令按固定顺序读、两轮之间随手打开 `/context` 也没
关系 —— 稳定的前缀有助于复用缓存。不存在通用的“好”百分比：换模型、压缩、工具定义变化和 provider 的缓存
有效期都会让它下降。新生成的输出，只有在之后的请求里发回去，才可能成为命中的输入。
