---
title: API 参考
---

# API 参考

SDK 的每一个公开名字，按模块分组。签名取自已发布的包；说明会指向在上下文里解释其行为的页面。

包本身导出常用的名字，从 `zettcode.sdk` 导入。其余都在子模块里，导入同样轻量。

| 模块 | 内容 |
| --- | --- |
| [`zettcode.sdk`](#zettcode-sdk) | `Client`、`Session`、`RunStream`、`prompt`、`prompt_sync`、`RunResult`、`Usage`、`Image`、`PlainCommand` 及其返回值、常用事件和处理函数、Bot 注册表与任务类型、worktree 管理及常用错误 |
| [`zettcode.sdk.client`](#zettcode-sdk-client) | `Client`、`Sessions`、`PluginReport`、`prompt`、`prompt_sync` |
| [`zettcode.sdk.session`](#zettcode-sdk-session) | `Session`、`RunStream` |
| [`zettcode.sdk.events`](#zettcode-sdk-events) | 所有事件、`AnyEvent` |
| [`zettcode.sdk.types`](#zettcode-sdk-types) | 方法返回的值 |
| [`zettcode.sdk.history`](#zettcode-sdk-history) | `HistorySource`、`NativeHistory`、`HistoryRead` |
| [`zettcode.sdk.external_history`](#zettcode-sdk-external-history) | `HistoryPage`、`HistoryEvent` |
| [`zettcode.sdk.handlers`](#zettcode-sdk-handlers) | 审批规则与处理函数类型 |
| [`zettcode.sdk.models`](#zettcode-sdk-models) | `list_models`、`available_models`、`add_model`、`update_model`、`remove_model` |
| [`zettcode.sdk.bots`](#zettcode-sdk-bots) | `BotRecord`、`BotRegistry`、注册表辅助函数 |
| [`zettcode.sdk.bot_tasks`](#zettcode-sdk-bot-tasks) | `BotTask`、`BotTaskStore`、`TaskStatus`、`VALID_TASK_STATUSES` |
| [`zettcode.sdk.worktrees`](#zettcode-sdk-worktrees) | `WorktreeInfo`、`WorktreeManager`、`sanitize_branch_name` |
| [`zettcode.sdk.bot_runner`](#zettcode-sdk-bot-runner) | `BotCoordinator`、协调器辅助函数、worker 提示词与对话记录 |
| [`zettcode.sdk.errors`](#zettcode-sdk-errors) | SDK 错误 |

## zettcode.sdk

可以直接从包里导入的名字：

```python
from zettcode.sdk import (
    CacheMode,
    Client,
    Session,
    RunStream,
    prompt,
    prompt_sync,
    RunResult,
    PlainCommand,
    PlainCommandContext,
    TextCommandResult,
    TurnCommandResult,
    Usage,
    Image,
    TextDelta,
    ReasoningDelta,
    ToolStarted,
    SubagentActivity,
    ToolProgress,
    ToolFinished,
    ServerToolStarted,
    ServerToolFinished,
    ApprovalRequested,
    QuestionAsked,
    Finished,
    approve_all,
    approve_commands,
    deny_all,
    add_model,
    available_models,
    list_models,
    update_model,
    remove_model,
    BotCoordinator,
    BotRecord,
    BotRegistry,
    BotTask,
    BotTaskStore,
    WorktreeInfo,
    WorktreeManager,
    BotNotFoundError,
    BotTaskNotFoundError,
    WorktreeError,
    ZettCodeError,
    ConfigurationError,
    RunError,
)
```

它们在第一次使用时才加载，所以导入这个包几乎没有开销。`dir(zettcode.sdk)` 能在不加载任何东西的情况下列出它们。

## zettcode.sdk.client

### `prompt`

```python
async def prompt(
    text,
    /,
    *,
    workspace=None,
    config=None,
    config_path=None,
    models=None,
    model=None,
    effort=None,
    permission=None,
    resume=None,
    images=(),
    mentions=False,
    on_approval=None,
    on_question=None,
    on_event=None,
    timeout=None,
    **settings,
) -> RunResult: ...
```

创建 client、运行一次请求、关闭 client，并返回结果。参数是 `Client` 和 `Client.run` 的并集。见[运行 Prompt](./running#一次性调用)。

### `prompt_sync`

```python
def prompt_sync(text, /, **options) -> RunResult: ...
```

`prompt` 的阻塞形式，给非异步代码用。在正在运行的事件循环里调用会抛出 `RuntimeError`。

### `Client`

```python
class Client:
    def __init__(
        self,
        workspace=None,
        *,
        config=None,
        config_path=None,
        models=None,
        model=None,
        effort=None,
        permission=None,
        resume=None,
        **settings,
    ) -> None: ...
```

某个工作区的 agent。是一个异步上下文管理器。配置的每个字段都是它自己的具名参数并带类型（`store=`、`max_iterations=`、`sessions_enabled=` …… 见[设置](./client#设置)）；不是设置的名字会直接报 `TypeError`。

| 抛出 | 何时 |
| --- | --- |
| `ConfigurationError` | 配置，或从中选出的模型、推理强度、权限不可用。 |
| `WorkspaceConflictError` | 另一个已打开的 client 在不同的目录里工作。 |
| `DaemonStartError` | 启动的后台 agent 一直没能联系上。 |
| `SendError` | `send` 没能找到任何人;`reason` 说明原因。 |
| `SessionNotFoundError` | `resume` 指向的会话读不出来。 |

#### 属性

| 属性 | 类型 | 含义 |
| --- | --- | --- |
| `workspace` | `Path` | 解析后的工作区目录。 |
| `config` | `ZettCodeConfig` | 生效的配置。 |
| `closed` | `bool` | `aclose()` 是否已运行。 |
| `session` | `Session` | 当前对话。 |
| `sessions` | `Sessions` | 已保存的对话。 |
| `models` | `tuple[ModelInfo, ...]` | 已配置的模型；当前的那个有标记。 |
| `model` | `ModelInfo` | 当前模型。 |
| `effort` | `str` | 下一次 run 使用的推理级别。 |
| `efforts` | `tuple[str, ...]` | 当前模型接受的级别。 |
| `permission` | `str` | shell 权限级别。 |
| `permissions` | `tuple[str, ...]` | `("deny", "ask", "safe", "full")`。 |
| `harness` | `bool` | just-in-time harness 是否开启。 |
| `usage` | `Usage` | 当前会话已花的用量。 |
| `plugins` | `PluginReport` | 已加载的插件、开关能碰到的每一个（`entries`），以及失败的。 |
| `bot_roles` | `tuple[BotRole, ...]` | 已加载插件注册的 Bot 角色模板。`BotRole` 定义在 `zettcode.session_mode`。 |
| `deliver(prompt, *, mode="steer", images=(), mentions=False, instructions=None, origin="event")` | `str` | 把一个不是来自读者的消息交给这个会话——别的会话、定时器、webhook。`"steer"` 直接进入正在运行的请求；`"followup"`（或空闲时到达的消息）成为下一轮。返回 `"steered"`、`"queued"` 或 `"started"`。 |
| `self_compaction` | `bool` | 模型是否可以自己压缩这个会话。 |
| `self_compaction_choice` | `bool \| None` | 这个会话自己的选择，`None` 表示跟随配置。 |

#### 方法

| 方法 | 返回 | 作用 |
| --- | --- | --- |
| `prompt(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers, cache, relay)` | `RunStream` | 在当前会话上发送 prompt。await 它得到 `RunResult`；迭代它得到事件。可选 `relay` 用于在 `direct` 用户消息旁记录来源元数据。 |
| `stream(...)` | `RunStream` | 与 `prompt` 是同一个方法。 |
| `run(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, keep_events)` | `RunResult`（可 await） | 把 `await client.prompt(...)` 写成调用。没有 `raw`。 |
| `use_model(name)` | `ModelInfo` | 选择模型；接受名字或 `ModelInfo`。名字先当显示名找，找不到再当模型 id 找；两者都必须只指向一个模型（否则抛 `ConfigurationError`）。 |
| `config_file` | `Path` | 模型从哪个配置文件读、写到哪个文件。 |
| `model_entries()` | `tuple[tuple[ModelInfo, Mapping], ...]` | 文件里列出的每个模型及文件为它写的键（按文件顺序）。 |
| `add_model(entry)` | `ModelInfo` | 把模型加到文件和本 client；正在用的模型不变。 |
| `update_model(which, changes)` | `ModelInfo` | 按名字或在 `model_entries()` 里的位置修改模型；值为 `None` 表示删除这个键。 |
| `remove_model(which)` | `ModelInfo` | 删除模型，返回之后正在用的模型。最后一个模型不能删。 |
| `use_effort(name)` | `str` | 选择推理级别。 |
| `use_compact_percent(percent)` | `tuple[ModelInfo, str \| None]` | 从下一次请求起改变压缩点(占窗口的比例,大于 0、至多 100),并改写配置文件。第二个值说明文件为什么没有写入,写入了就是 `None`。 |
| `use_permission(name, *, remember=True)` | `str` | 选择权限级别；从下一条 shell 命令起生效。`remember=False` 不改动会话记住的级别，用于只覆盖这一次运行的选择。 |
| `mentions(query="", *, limit=50)` | `tuple[MentionInfo, ...]` | 匹配查询的 `@` 资源，用于补全菜单。开启 `sessions_enabled=True` 时，正在运行的其他会话排在最前，和终端一致。 |
| `await join_sessions(on_message, *, direct=False)` | `bool` | 加入会话 broker，让其他 ZettCode 会话找得到它、给它发消息。`on_message` 收到每条 `IncomingMessage` 并返回 `Receipt`；返回 `False` 表示该 client 未开启会话功能。`direct=True` 表示这个 client 会把带 `IncomingMessage.direct` 的消息当作读者本人的 prompt 来运行(见 `send_back`)。 |
| `set_plugin_enabled(name, enabled)` | `PluginEntry` | 记下**下次启动**是否做某个插件的活，并返回它按列表现在的样子。装进来的插件写进插件开关文件；编译进程序的写进配置文件——程序实际用的那个(`config_file`)，不是建 client 时传的 `config_path=`。这个进程不会加载或卸载任何东西。名字不能切换时抛 `ValueError`。 |
| `await send(to, text, *, direct=False, mode="steer")` | `Delivered` | 按 handle 或 id 给另一个会话发消息，内容视为读者本人所写；需要先 `join_sessions`。`mode` 说明对方忙碌时怎么处理：`"steer"`（默认）直接交给正在运行的请求，`"followup"` 等那次请求结束。`direct=True` 时，支持的会话(`Peer.direct`)把这段文字当作自己的 prompt 运行，并把最终回答发回来；对其他会话该标记被忽略(`Delivered.direct` 说明实际发生了什么)。没有人能收到时抛出 `zettcode.sdk.errors.SendError`(`reason` 说明原因)。 |
| `await send_back(message, text)` | `Delivered \| None` | 把运行了 `direct` 消息的那一轮的最终回答，以本会话 agent 的身份发回给发送方。发送方已经离开不算错误：返回 `None` 表示没有发出。 |
| `reachable` | `bool` | 会话 broker 此刻是否连着。 |
| `handle` | `str` | 其他会话称呼本会话的名字，注册之前为 `""`。 |
| `peers()` | `tuple[Peer, ...]` | 已在 broker 注册的其他会话，取自内存(不会向 broker 查询)。 |
| `watch_peers(callback)` | — | 当对等会话变化、或 broker 断开/恢复时调用 `callback()`(无参数)；传 `None` 停止。状态请读 `peers()` 和 `reachable`。 |
| `send_limits` | `SendLimits` | broker 接受发送方的什么，前端可据此在发送前拒绝。 |
| `watch(session_id)`、`unwatch(session_id)` | — | 请求实时得知另一个会话的回合在说什么；连接断开后仍然有效。只有被人观看时，会话才发布流。 |
| `watch_streams(callback)` | — | 对被观看会话的回合的每个事件，在事件循环上调用 `callback(StreamEvent)`；传 `None` 停止。流出来的只是一种视图而不是记录：可能漏掉片段，回合结束后以存储的对话为准。 |
| `relay(message, *, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers)` | `RunStream` | 为另一个会话发来的消息跑一轮，模型读到的内容带有发送者信息。 |
| `await usage_ledger()` | `WorkspaceUsage` | 工作区每个已存会话花的用量，按会话、模型和天。 |
| `await session_stats(ids=None)` | `tuple[SessionStatsInfo, ...]` | 若干会话在存储里的统计；不传 id 就是当前会话。 |
| `self_compaction_default` | `bool` | 没做过选择的会话会怎样（`[compaction] self`）。 |
| `use_self_compaction_default(enabled)` | `Path` | 把这个默认值写进配置文件并立即生效；文件不存在或无法编辑时抛 `ConfigurationError`。 |
| `use_self_compaction(choice)` | `bool` | 允许模型自己压缩这个会话（`True`）、停掉（`False`），或跟随默认值（`None`）。 |
| `await check_models(*, timeout=30)` | `tuple[ModelCheck, ...]` | 对每个配置的模型各问一个短问题，和 `zettcode doctor` 一致。 |
| `aclose()` | — | 停止进行中的 run 并释放一切。重复调用是安全的。 |

`use_model`、`use_effort` 和 `use_permission` 在选择不存在时抛出 `ConfigurationError`，消息里列出有效的选项。

### `Sessions`

即 `client.sessions`。

| 方法 | 返回 | 作用 |
| --- | --- | --- |
| `await list(*, limit=20)` | `list[SessionInfo]` | 已保存的会话，最近活跃的在前。 |
| `new(*, mode="general", bot_id=None)` | `Session` | 按指定模式开始一段空对话并设为当前。 |
| `await delete(session_id, *, workspace=None, expected_bot_id=None)` | `None` | 永久删除已保存的原生会话。工作区选择与归属检查见下文。 |
| `await open(session_id)` | `Session` | 继续一段已保存的对话并设为当前。 |
| `await latest()` | `Session \| None` | 继续最近活跃的那段。 |
| `await read_history(source, *, before=None)` | `NativeHistory \| HistoryPage` | 读取[本地会话历史](./sessions#读取历史)，不打开会话。 |
| `await read(session_id)` | `StoredSession` | 读取一段已保存的对话但不把它设为当前：`open` 里昂贵的那一半，可以在 run 进行时调用。 |
| `read_blocking(session_id)` | `StoredSession` | 同上，在调用线程里执行，给已经在工作线程里的代码用。 |
| `install(stored)` | `Session` | 把 `StoredSession` 设为当前：`open` 里便宜的那一半。run 进行中抛 `SessionBusyError`。 |

调用 `delete` 时，不传 `workspace` 或传入空白字符串，使用 client 自己的工作区。传入其他工作区（字符串或 `Path`）时，
会在同一存储根目录下选择该工作区的会话，不切换 client 的对话。若删除的是当前会话，则先切换到一个新会话。
传入 `expected_bot_id` 时，删除目录前会在会话生命周期锁内检查：目标必须仍是 `bot` 模式，且归属于指定的 Bot。

会话 ID 不存在或无效时抛 `SessionNotFoundError`；当前会话有运行在进行时抛 `SessionBusyError`；另一个进程占用会话时抛
`SessionLockedError`；模式或归属不匹配时抛 `ConfigurationError`；client 已关闭时抛 `ClientClosedError`。
非空白的 `expected_bot_id` 若无效，则抛 `ValueError`。

`StoredSession(id, title, model, usage, records)`：`records` 是解析后的文件，给自己绘制对话的前端用；它的类型属于 engine，请不要依赖它的结构。

### `HarnessLibrary`

`client.harnesses`：用户级的命名 harness 库（shell 里的 `zettcode harness`，所有工作区共用）。下载必须先看过才保存，所以安装和更新各是两步：`preview_*` 下载并检查（不导入、不保存），返回 `HarnessPreview`；另一个方法带回它的 `commit` 和 `digest`，只有下载结果仍然是当初展示的那一份才保存。每个方法出错都抛 `ValueError`，内容是库自己的说明（没装 git、名字被占用、更新被拒绝等）。

| 方法 | 返回 | 作用 |
| --- | --- | --- |
| `await entries()` | `list[HarnessEntry]` | 所有 harness，带 manifest 和文件列表。 |
| `await entry(name)` | `HarnessEntry` | 一个 harness。 |
| `await preview_add(source, *, name=None)` | `HarnessPreview` | `owner/repo`、`owner/repo@ref` 或 GitHub URL，检查后返回。 |
| `await add(source, *, commit, digest, name=None)` | `HarnessEntry` | 保存 `preview_add` 展示过的那份，固定在它的 commit。 |
| `await preview_update(name, *, force=False)` | `HarnessPreview` | 更新会改变什么（`changes`、`up_to_date`）。 |
| `await update(name, *, commit, digest, force=False)` | `HarnessEntry` | 用 `preview_update` 展示过的那份替换。 |
| `await fork(name, new)` | `HarnessEntry` | 复制成新名字，不带上游。 |
| `await remove(name)` | — | 删除；正在使用或正在更新时被拒绝。 |

`HarnessEntry(name, origin, commit, state, in_use, repositories)`：用 `entry(name)` 取单个 harness 时 `state` 是 `ok`、`changed`、`missing` 或 `damaged`，`entries()` 列表里为空（不读 harness 的字节）。`HarnessRepository(name, version, description, tools, files, error, file_count)`：`entries()` 的 `files` 为空、只给 `file_count`，`entry(name)` 才有文件名。`HarnessPreview(action, name, source, commit, digest, version, description, tools, banned, files, size, changes, up_to_date, caution, links)`：`links` 是 `files` 里每个符号链接及其指向，前端应把它放在文件列表旁边显示。`commit` 是预览报告的 40 位、`digest` 是 64 位十六进制，别的内容会在开始下载前抛 `ValueError`。下载、更新、fork 和删除在同一个库里一次只跑一个（`client.harnesses` 是每个 client 一个）：一个在跑时再来一个会抛 `ValueError`，不会排队等。`update` 和 `remove` 可以带一个 `guard`，在文件真正改动前调用。`in_use` 每次询问时从 client 所用的配置文件读取，所以启动之后做的 `/harness use` 也能看到；`entries()` 返回的 `HarnessEntry.state` 为空（读它要读完每个字节），`entry(name)` 才有。库不需要模型，所以 `zettcode-server` 在配置模型之前也能回答。选定所有会话共用的 harness（`/harness use`）和保存会话自己的 harness 是命令，不是这里的方法。

### `PluginReport`

冻结的 dataclass：`loaded: tuple[str, ...]`、`failures: tuple[str, ...]`、`plain_commands: tuple[PlainCommand, ...]`、`entries: tuple[PluginEntry, ...]`、`triggers: tuple[TriggerInfo, ...]`。运行时启动之前 `triggers` 是空的；启动之后它是插件注册的每个触发器现在在哪儿——一个 `TriggerInfo(name, scope, state, detail)`，`scope` 是 `process` 或 `machine`，`state` 是 `pending`、`standby`、`running`、`skipped`、`finished`、`failed` 或 `stopped`，`detail` 说明 `standby`、`skipped` 和 `failed` 的原因。

## zettcode.sdk.models

配置文件里的模型,用于在还没有 client 时把一台机器配好。见[还没有 client 时的模型](./client#还没有-client-时的模型)。

```python
def list_models(path=None) -> tuple[ModelInfo, ...]: ...
def available_models(workspace=None, *, path=None, failures=None) -> tuple[ModelInfo, ...]: ...
def add_model(entry, *, path=None) -> tuple[ModelInfo, ...]: ...
def update_model(name, changes, *, path=None) -> tuple[ModelInfo, ...]: ...
def remove_model(name, *, path=None) -> tuple[ModelInfo, ...]: ...
```

`list_models` 只读取配置文件。`available_models` 还会为 `workspace` 加载已安装插件提供的模型（不构建 client、不打开会话）；若传入 `failures`，每个插件加载失败都会追加到其中。

`entry` 和 `changes` 用文件里的键(`model`、`token`、`display_model`、`base_url`、`anthropic`、`responses_api`、
`chat`、`multimodal`、`temperature`、`context_window`、`compact_percent`、`reasoning_efforts`)。`path` 默认是 `$ZETTCODE_CONFIG` 或
`~/.zettcode/config.toml`。每次调用返回整个列表,没有模型被标为 active;读不回来的文件会被拒绝;最后一个模型不能删。`changes` 里值为 `None` 的键会从条目里删掉:`{"temperature": None}` 回到提供商自己的默认值,`{"anthropic": None, "chat": True}` 把模型改成 chat completions,而不会留下 `anthropic = false`。

## zettcode.sdk.session

### `Session`

一段已保存对话的句柄。从 `client.session`、`client.sessions` 或 `Session.fork()` 获得。

#### 属性

| 属性 | 类型 | 含义 |
| --- | --- | --- |
| `id` | `str` | 会话的身份。 |
| `title` | `str \| None` | 它的名字，没有时为 `None`。 |
| `usage` | `Usage` | 这个会话累计花的用量。 |
| `locked` | `bool` | 是否有别的进程打开着它。 |
| `retake()` | `bool` | 再次尝试拿下别的进程曾占用的对话的锁；本 client 持有锁时返回 `True`。 |
| `tasks()` | `tuple[TaskInfo, ...]` | 模型为这段会话维护的计划；`TaskInfo(status, content)`，`status` 为 `pending`、`in_progress` 或 `completed`。 |
| `path` | `Path` | 对话保存的文件。 |
| `current` | `bool` | 下一次 run 是否无需切换就用它。 |
| `mode` | `str` | 会话的运行模式（默认为 `general`，Bot 会话为 `bot`）。 |
| `bot_id` | `str \| None` | 归属的 Bot ID，未指定时为 `None`。 |

`set_mode(mode, *, bot_id=None, remember=True)` 返回规范化后的模式，默认保存模式及其归属。
`remember=False` 只修改内存里的当前会话。会话被锁定时抛 `SessionLockedError`，值无效时抛 `ValueError`。

#### 运行

| 方法 | 返回 |
| --- | --- |
| `prompt(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers, cache, relay)` | `RunStream` |
| `stream(...)` | `RunStream`（同一个方法） |
| `await run(prompt, *, images, mentions, instructions, on_approval, on_question, on_event, timeout, keep_events, cache)` | `RunResult` |
| `await ask(question, *, on_event=None, timeout=None, cache="read", origin="reader", watched=None)` | `str` |
| `ask_stream(question, *, on_event=None, timeout=None, cache="read", origin="reader", watched=None)` | `RunStream` |
| `steer(prompt, *, images=(), mentions=False)` | `str \| None` |
| `await resumable()` | `ResumeInfo \| None` |
| `resume_stream(*, on_approval, on_question, on_event, timeout, raw, keep_events, defer_answers)` | `RunStream` |
| `await resume(*, on_approval, on_question, on_event, timeout)` | `RunResult` |

`cache` 取 `"read_write"`（默认）、`"read"` 或 `"off"`；侧问默认 `"read"`，因为它的回答不会被重放，不值得写进缓存。
见 `zettcode.sdk.types` 里的 `CacheMode`。

`origin` 说明是谁在问，并随这一问一答记录下来：`"reader"` 是读者自己问的，插件替自己问则传插件名（`"recap"`）。
恢复会话时会恢复读者的侧问，跳过插件的，免得模型写给自己的指令被当成读者的话重新出现；想显示的部分由你自己画成一条
消息。`watched` 用来覆盖 origin 推出的结论，但它只管"重开时恢不恢复"：它不会让前端把这一问一答画出来 —— 终端照样
丢掉不是自己开的那一轮 —— 所以设了它却没真画过的插件，重开后会多出一行谁也没见过的 `btw`。两者都不影响事件流：迭代
这个 run 的人照样收到每一个事件，画不画由前端决定。这两个字段都没有的旧会话文件，一律按"没人看过"处理。

`prompt` 在调用处抛出：`ValueError`（空 prompt、错误的 `timeout`）、`TypeError`（某一部分不是文本或 `Image`）、`ConfigurationError`（给读不了图的模型发图片）、`SessionBusyError`、`ClientClosedError`。await 或迭代 run 时抛出 `RunError`、`RunTimeoutError`、`SessionLockedError`、引擎不认识的 `cache` 词（在 run 启动时检查），以及处理函数抛出的任何东西。

#### 操作对话

| 方法 | 返回 | 抛出 |
| --- | --- | --- |
| `await history()` | `list[Message]` | `SessionNotFoundError` |
| `await nodes_page(cursor=None, limit=50)` | `NodePage`；最近或更早一页的有界对话预览，包含所有分支 | 读取/游标/数量错误抛 `SessionNotFoundError`，`ClientClosedError` |
| `await node(message_id)` | 原始 `TreeNode \| None`；允许完整读取日志 | `SessionNotFoundError`、`ClientClosedError` |
| `await tree()` | `list[TreeNode]`；首次请求存储前返回 `[]` | 文件损坏或不可读时抛 `SessionNotFoundError`；`ClientClosedError` |
| `await rewind(message_id: str \| None)` | `bool`；选定节点之后或空起点；已在该位置时返回 `False`，不写入或重新安装上下文 | `ValueError`、激活时的 `SessionNotFoundError`、`SessionBusyError`、`SessionLockedError`、`ClientClosedError`、`OSError` |
| `await rename(title)` | `str` | `ValueError`、`SessionLockedError`、`SessionBusyError` |
| `await name_it()` | `str \| None` | — |
| `await fork()` | `Session` | `SessionNotFoundError`、`SessionBusyError` |
| `await export(path=None)` | `Path` | 没有任何已保存内容时抛 `ValueError` |
| `await context()` | `ContextReport \| None` | — |
| `await compact()` | `Compaction \| None` | `NothingToDoError`、`SessionLockedError`、`SessionBusyError` |

见[会话](./sessions)。

### `TreeNode`

`zettcode.sdk.session` 中的冻结 dataclass，也从 `zettcode.sdk.TreeNode` 导出。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `id` | `str` | 原始消息节点 id。 |
| `parent_id` | `str \| None` | 前一个节点；`None` 表示空起点。 |
| `message` | `Message \| None` | 公开消息；隐藏消息或系统消息为 `None`。 |
| `active` | `bool \| None` | `tree()` 中表示所选祖先链成员；`nodes_page()` 和 `node()` 中未知（`None`）。 |
| `in_context` | `bool` | 原始消息的 `include_in_messages` 标记；`/btw`、recap 等旁路请求为 `False`。构造时默认 `True`。 |
| `created_at` | `datetime \| None` | 已存储消息的创建时间，使用 UTC。构造时不传时间戳则默认 `None`。 |

### `NodePage` 和 `NodeCursor`

冻结 dataclass，从 `zettcode.sdk` 和 `zettcode.sdk.session` 导出。
`NodePage.nodes: tuple[TreeNode, ...]` 保存按文件顺序排列的原始预览（文字最多 160 字符，不携带图片或完整工具结果）。
SYSTEM/AGENT 指令不返回；`limit` 计算可见节点。每次最多读取三页原始记录补足数量，空页或不足一页仍可能带游标。
`NodePage.cursor: NodeCursor | None` 指向更早记录；只有 `None` 表示分页结束。`NodeCursor.session_id: str` 捕获会话，
`NodeCursor.offset: int` 是只追加文件中不包含该位置的字节边界。需要时才用 `nodes_page(cursor=page.cursor)`
读取更早页；新追加的消息不会进入旧游标。无需完整读取、检查会话头或扫描分支。`in_context` 是可重放性，不是当前
分支成员关系。确认时 `node(message_id)` 取得原文，允许完整解析文件；`tree()` 保留完整树接口。
SDK 分页保留对话角色和旁路消息；终端 `/rewind` 对每批结果过滤，只显示 `role="user"` 且 `in_context=True`
的节点，包括旧分支和已压缩的提问。过滤后为空时仍保留游标。

### `RunStream`

一次 run。由 `prompt`、`stream` 和 `resume_stream` 返回。

| 成员 | 含义 |
| --- | --- |
| `await run` | 取走其余的事件，并返回 `RunResult`。 |
| `async for event in run` | 事件一发生就产出。 |
| `async with run` | 离开代码块时关闭 run。 |
| `await run.aclose()` | 停止 run 并让 client 恢复空闲。重复调用是安全的。 |
| `run.result` | `RunResult`，run 自行结束之前为 `None`。 |

## zettcode.sdk.events

每个事件都是冻结的 dataclass，派生自 `Event(session_id: str)`。

| 类 | `session_id` 之外的字段 |
| --- | --- |
| `TextDelta` | `text` |
| `ReasoningDelta` | `text` |
| `ReasoningStarted` | — |
| `ReasoningFinished` | — |
| `ToolStarted` | `call_id`、`name`、`arguments` |
| `SubagentActivity` | 父级 `task` 调用的 `call_id`、`activity` —— 单行实时状态，不是工具结果 |
| `ToolProgress` | `call_id`、`output` —— shell 工具运行期间发出的实时片段输出 |
| `ToolFinished` | `call_id`、`name`、`output`、`ok`、`skipped=False` |
| `ServerToolStarted` | `call_id`、`name`、`arguments` —— 由端点执行的工具，例如联网搜索 |
| `ServerToolFinished` | `call_id`、`name`、`arguments`、`output`、`ok` —— 查询词、结果页面，以及是否成功 |
| `ApprovalRequested` | `call_id`、`command`、`timeout_seconds=None`、`remember_supported=False` |
| `QuestionAsked` | `call_id`、`question`、`options=()`、`allow_multiple=False` |
| `UsageUpdated` | `usage` |
| `CompactionStarted` | — |
| `CompactionDelta` | `text` |
| `CompactionFinished` | `applied`、`compaction=None` |
| `ModelStopped` | `reason`、`message=None` |
| `Steered` | `text` |
| `SteeringFinished` | — |
| `SteeringInterrupted` | `text` |
| `Notice` | `text`, `level` |
| `Finished` | `text` |
| `RawEvent` | `event` |

`AnyEvent` 是它们全部的联合类型。

### `ApprovalRequested`

| 成员 | 含义 |
| --- | --- |
| `approve(*, remember=False)` | 让命令运行。`remember` 仅在 `remember_supported` 时有效。 |
| `deny()` | 拒绝它。 |
| `answered` | 是否已被处理，无论是你还是 run 的处理函数。 |
| `approved` | `True`、`False`，未作答时为 `None`。 |

### `QuestionAsked`

| 成员 | 含义 |
| --- | --- |
| `answer(text)` | 回答它。空答案抛出 `ValueError`。 |
| `decline()` | 告诉模型它被取消了。 |
| `answered` | 是否已被回答或拒答。 |

第一个答案生效。重复同样的答案无害；相反的答案抛出 `ValueError`。见[审批与提问](./approvals#重复作答)。

## zettcode.sdk.types

都是带 `__slots__` 的冻结 dataclass，`CacheMode` 除外：它是缓存模式的那几个词。

### `CacheMode`

`"read_write"`（默认，对话里的一轮用它）、`"read"`（复用已经热起来的前缀，但不把这次请求自己的内容标进缓存 ——
侧问用它，因为它的回答不会被重放）、`"off"`（完全不带缓存指令）。各家 provider 能照做到什么程度由它自己决定：
自动缓存的 provider 没有客户端写入开关，所以它那里 `"read"` 和 `"read_write"` 一样，`"off"` 只是不带路由 key。

### `Usage`

`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_write_tokens`、`reasoning_tokens`（都是 `int`，默认 `0`）、`seconds: float`、`requests: int`、`context_tokens: int`、`cache_reported: bool`（默认 `True`；放在最后，位置参数的顺序不变）。

| 成员 | 含义 |
| --- | --- |
| `total_tokens` | 输入加输出。 |
| `cache_hit_rate` | 输入中来自缓存的比例；没有输入或未测量时为 `None`。 |
| `output_rate` | 每秒模型时间生成的 token 数，或 `None`。 |
| `since(earlier)` | `earlier` 之后花的用量；计数不会低于零，并沿用后一次读数的 `cache_reported`。 |

### `RunResult`

| 字段 | 类型 |
| --- | --- |
| `text` | `str` |
| `session_id` | `str` |
| `usage` | `Usage` |
| `tools` | `tuple[ToolRecord, ...]` |
| `stop` | `str \| None` |
| `stop_message` | `str \| None` |
| `questions` | `tuple[str, ...]` |
| `events` | `tuple[Event, ...]` |

属性：`ok`（`stop is None`）和 `failed_tools`。

### `ToolRecord`

`id`、`name`、`arguments: dict`、`output: str`、`ok: bool`、`skipped: bool = False`。

### `Image`

`Image(data: bytes, media_type: str)` 和 `Image.from_path(path)`。媒体类型：`image/png`、`image/jpeg`、`image/gif`、`image/webp`。数据为空或类型不对时抛出 `ValueError`。

### `ModelInfo`

`name`、`model`、`context_window: int`、`multimodal: bool`、`efforts: tuple[str, ...]`、`active: bool = False`。

### `SessionInfo`

`id`、`title: str or None`、`created_at: datetime`、`updated_at: datetime`、`model`、`context_tokens`、
`context_window`、`cache_hit_rate`、`session_cache`、`mode: str = "general"` 和 `bot_id: str or None = None`。

### `Message` 和 `ToolCallInfo`

`Message(role, text, tool_calls=(), tool_call_id=None, tool_name=None, ok=True, images=0)`。
`ToolCallInfo(id, name, arguments)`。

### `MentionInfo`

`token`、`kind`、`name`、`description`。

### `PluginEntry`

`name`、`origin`、`required`、`enabled`、`failure`、`setting`、`switchable`、`why`。`plugins()` 列出的一个插件：它自称的名字、发布它的 entry-point 名字（开关就用这个名字写）、
程序是否离不开它、**下次启动**是否做它的活、在这里加载失败的原因、决定该插件的配置键（`"skills.enabled"`，由 `[plugins] disable` 管的为空）、
面板能不能给它画开关，以及不能时为什么。

### `IncomingMessage`

`sender_id`、`sender`、`text`、`via`、`hops`、`direct`、`mode`。另一个 ZettCode 会话发来的消息:`join_sessions` 交给回调的就是它,`relay` 回答的也是它。`via` 为 `"user"` 表示对方读者亲手所写,`"agent"` 表示对方 agent 所写,`"external"` 表示发消息的不是 ZettCode 会话。`mode` 是 `"steer"`（默认：交给正在运行的请求）或 `"followup"`（等那次请求结束）；无法转向的前端按 follow-up 处理并回答 `"queued"`。

### `Receipt`、`Delivered`

`Receipt(accepted, reason="", disposition="")` 是 `join_sessions` 的回调返回给发送方的:消息是否被收下、不收的原因、以及它的回合是 `"started"`(已开始)、`"steered"`(已交给正在运行的请求)、`"queued"`(排队中) 还是 `"delivered"`(聊天窗口收下但不启动回合)。`Delivered(to, disposition, direct)` 是 `send` 的返回值:收下消息的会话的 handle、同样的 disposition，以及 broker 是否把它当作该会话自己的 prompt 交付。`IncomingMessage.direct` 为真表示发送方是某个人的一对一聊天窗口：用 `session.prompt()` 运行 `text`，再用 `send_back` 把最终回答送回；回合失败、没有结束或什么也没写时，应送回 `zettcode.sdk.types` 里的 `DIRECT_FAILED`、`DIRECT_UNFINISHED`、`DIRECT_EMPTY` 这几行，`is_direct_notice(text)` 用来把它们和正常回答区分开。

### `Peer`、`SendLimits`、`StreamEvent`、`Relay`

`Peer(session_id, handle, title, workspace, status, kind, direct, work_started_at, started_at)` 是另一个已注册的会话(`status` 为 `"idle"` 或 `"working"`；`kind` 为 `"zettcode"` 或 `"external"`；`direct` 表示它会把直接消息当作自己的 prompt 运行)。`SendLimits(max_text, rate_limit, rate_window, max_hops)` 是 broker 接受的上限。`StreamEvent(session_id, kind, text, call_id, name, brief, ok)` 是被观看的回合说的一件事:`kind` 为 `"begin"`、`"text"`(回答的更多内容)、`"thinking"`、`"tool"`(开始；带 `name` 和一行 `brief`)、`"tool_end"`(`ok`)或 `"end"`(回合的产物在存储的对话里)。`Relay(sender_id, sender, via, hops, group)` 是 `Message.relay`:一条存下来的、来自其他会话的用户消息是谁发的（以及所属群聊名，若有）；读者自己输入的为 `None`。

`started_at` 是报告会话的客户端启动时间，`work_started_at` 是当前回合开始时间；都是 epoch 秒数，未知时为 `None`。回合结束只清除 `work_started_at`。daemon 驱动可用 `Client.report_work(start)` 包住重试和命名，整轮结束后调用 `Client.report_work(None)`。

### `DaemonInfo` 与 `zettcode.sdk.daemons`

后台 agent 通过 `zettcode.sdk.daemons` 运行和列出:`list_daemons()` 为本机上的每一个返回 `DaemonInfo`（包括 `session_id`、`workspace`、`status`、`name`、`title`、`model`、`effort`、`permission`、`pid`、`started_at`、`updated_at` 和 `work_started_at`）;`await spawn_daemon(...)` 启动一个并返回它的 `DaemonInfo`(一直没能连上时抛出 `DaemonStartError`);它的 `result_file` 指定一个文件，daemon 会在回答发送方之前，把第一次直发回合的结果写入其中且只写一次；它只为启动它的会话（`parent_session_id`）发来的直发回合写入，没有父会话时什么都不记录;`await stop_daemon(session_id)` 停止一个;`daemon_log(session_id, *, lines=200)` 读取它日志的末尾。

### `Totals`

用量账本里一份计数:`requests`、`input_tokens`、`output_tokens`、`cache_read_tokens`、`reasoning_tokens`（都是 `int`），以及 `cache_reported`（有计入的回复没报告缓存读取时为 `False`），并提供算好的 `total_tokens` 与 `cache_share`（没有输入或未测量时为 `None`）。

### `SessionTotals`、`ModelTotals`、`DayTotals`、`WorkspaceUsage`

`SessionTotals(id, title, started, updated, tokens, models, entries)`;`ModelTotals(model, tokens)`;`DayTotals(day, tokens)`。`WorkspaceUsage(sessions, models, days, total)` 就是 `usage_ledger()` 的返回值:会话最近活动的在前,模型用得最多的在前,天从早到晚。

### `SessionStatsInfo`

`id`、`entries`、`requests`、`input_tokens`、`output_tokens`、`cache_read_tokens`、`reasoning_tokens`、`cache_reported`,并提供算好的 `total_tokens` 与 `cache_share`（没有输入或未测量时为 `None`）。终端 `/resume` 面板的一行。

### `ModelCheck`

`model`、`model_id`、`ok`、`seconds`、`detail`、`input_tokens: int | None`、`output_tokens: int | None`。一个模型对 `check_models()` 的回答。

### `ContextReport` 和 `ContextShare`

`ContextReport(window, used, measured_by, shares=(), partial=False, from_provider=False)`，带属性 `free` 和 `fraction`，以及 `measured`（分词器数出的 token 数，`shares` 加起来就是它；`used` 可能是供应商自己的计数）、`estimated`（`shares` 是按每 token 几个字符估的）和方法 `percent(tokens)`（占窗口的百分比）、`share(tokens)`（占 `measured` 的百分比，也就是上下文花在了哪里）。`ContextShare(name, tokens, items=0)`。

### `Compaction` 和 `ResumeInfo`

`Compaction(summary, compressed, kept)`。`ResumeInfo(kind, description)`。

## zettcode.sdk.history

`HistorySource(session_id, workspace=None, harness="zettcode")` 指定要读取的本地历史。省略 `workspace` 或传空白字符串时使用 client 的工作区；省略 `harness` 或传空字符串时读取原生历史。

`HistoryRead` 是 `NativeHistory | HistoryPage`。`NativeHistory.messages` 包含原生会话当前分支的消息，包括已压缩的旧消息。这是一份快照，不接受分页游标。

## zettcode.sdk.external_history

`HistoryPage(events, older)` 包含按时间顺序排列的 `HistoryEvent(turn, kind, payload)` 记录。如果 `older` 不是 `None`，用同一来源再读一次，传入 `before=older` 就能读取上一页。一轮对话、一次工具调用及其结果都可能跨页；按轮次和调用 ID 配对。读取规则见[历史指南](./sessions#读取历史)。

## zettcode.sdk.handlers

| 名字 | 含义 |
| --- | --- |
| `approve_all(request)` | 批准一切。 |
| `deny_all(request)` | 拒绝一切。 |
| `approve_commands(*commands)` | 返回一个处理函数，批准列出的命令，拒绝其余。规则为空白或含 shell 字符时抛出 `ValueError`。 |
| `ApprovalHandler` | `Callable[[ApprovalRequested], bool \| None \| Awaitable[bool \| None]]` |
| `QuestionHandler` | `Callable[[QuestionAsked], str \| None \| Awaitable[str \| None]]` |
| `SHELL_META` | 会让命令无法匹配前缀规则的字符。 |

## zettcode.sdk.bots

`BotRecord` 包含 `bot_id`、`name`、`workspace`（`Path`）、`role`、`session_id`、`worker_permission`、`max_concurrency`、
`model`、`effort`、`custom_prompt`、`base_branch`、`pinned`、`deleting`、`generation`、`created_at` 和 `updated_at`。
注册表在创建时设置 `generation`，使相同 ID 下重新创建的 Bot 仍有独立的身份。时间字段为 Unix 时间戳（秒）。
角色默认为 `orchestrator`，worker 权限默认为 `full`，最大并发数默认为 5。

`BotRegistry(path=None, *, clock=None)` 将记录保存在 JSON 文件中（默认 `~/.zettcode/bots.json`）。`list`、`find` 和 `get`
默认跳过 `deleting` 记录，传入 `include_deleting=True` 才会包含。记录不可用时，`find` 返回 `None`，`get` 抛出
`BotNotFoundError`。`delete(bot_id, *, include_deleting=True, expected_generation=None)` 只移除注册记录，可拒绝来自旧
`generation` 的删除请求。要完整清理 Bot，请用 `BotCoordinator.delete_bot`。

模块级函数 `list_bots(*, path=None)`、`get_bot(bot_id, *, path=None)`、`create_bot(name, workspace, *, path=None, ...)`、
`update_bot(bot_id, *, path=None, **fields)` 和 `delete_bot(bot_id, *, path=None)` 对应注册表操作。`create_bot` 接受记录中
从 `bot_id` 到 `pinned` 的配置字段。`verify_bot_session_ownership(workspace, session_id, bot_id, *, root=None)` 检查保存的
模式与归属；`detach_bot_session_metadata(workspace, session_id, bot_id, *, root=None, strict=False)` 则在会话锁内把归属
匹配的会话重置为 `general`，不删除历史。`strict=True` 时，锁被占用或写入失败会抛 `ConfigurationError`。

## zettcode.sdk.bot_tasks {#zettcode-sdk-bot-tasks}

每个 Bot 拥有一个 JSON 账本，记录它派发的 worktree 任务（默认 `~/.zettcode/bot-tasks/<bot_id>.json`）。账本带版本号
（`"version": 2`）；版本不是 2 的账本（没有版本标记、旧版本，或更新版本写出的格式）在读取时直接丢弃而不迁移，下一次
写入保存当前格式。

`BotTask` 记录 `task_id`、`bot_id`、`title`、`prompt`、`status`、`note`、`branch`、`base_ref`、
`worktree_path`（`Path` 或 `None`）、`daemon_session_id`、`permission`、`model`、`effort`、`created_at` 和
`updated_at`。`TaskStatus` 为 `running`、`completed`、`failed` 或 `cancelled`（`VALID_TASK_STATUSES`）。记录只在派发时创建
一次，状态为 `running`；之后只有 `status` 和 `note` 会变化，只能经 `update_task` 或 `cancel_task`（显式取消）修改，绝不会由
worker 回信自动修改。账本里没有队列、依赖图、结果文件或验收状态。

`BotTaskStore(tasks_dir=None, *, clock=None)` 在文件锁保护下持久化每个 Bot 的账本；无法读取的账本会先在旁边备份再替换。
`allocate_task_id(bot_id)` 返回新的 `t-<8 位十六进制>` id。
`create_task(bot_id, title, prompt, *, task_id=None, branch="", worktree_path=None, daemon_session_id=None,
model=None, effort=None, permission=None, base_ref=None)` 创建并保存 `running` 记录（空白标题或提示词、非法任务 id 与重复 id 抛
`ConfigurationError`）。`list_tasks(bot_id)` 按 `created_at`、再按 `task_id` 排序返回任务；`get_task(bot_id, task_id)` 在不存在时
抛 `BotTaskNotFoundError`。`update_task(bot_id, task_id, *, status=None, note=None)` 只修改 Bot 拥有的字段，按四种已存状态校验，
移动 `updated_at`，状态非法抛 `ConfigurationError`，任务不存在抛 `BotTaskNotFoundError`。`delete_task(bot_id, task_id)` 返回被删除
的记录；`delete_bot_tasks(bot_id)` 删除整个账本（账本不存在不算错误）。

## zettcode.sdk.worktrees

`WorktreeInfo(path, branch, base_ref, repo_root, head_commit="", branch_created=False)` 中的 `path` 和 `repo_root` 为
`Path`；`branch_created` 表示创建 worktree 时是新建分支，还是复用已有分支。
`WorktreeManager(root=None)` 管理 Git worktree。`await create(bot_id, task_id, workspace, *, branch=None,
base_ref=None, generation="", attempt="")` 返回 `WorktreeInfo`；`generation` 和 `attempt` 将目录和默认分支限定在
一次启动内。`await remove(workspace, worktree_path, *, force=True, delete_branch=None)` 移除 worktree，如果指定了分支，
也会删除该分支。`list_worktrees(workspace)` 和 `status_summary(worktree_path)` 都是异步方法。
`sanitize_branch_name(raw)` 规范化分支名；规范化后没有可用字符时抛 `WorktreeError`。

## zettcode.sdk.bot_runner {#zettcode-sdk-bot-runner}

`BotCoordinator` 协调 Bot CRUD、worktree 任务派发与任务记录更新。它不拥有自己的 broker 会话：派发通过 Bot 会话自己的客户端
（`bot_client`）发送执行说明，worker 的回复作为普通来信到达该会话。`bind_host(*, bot_client=None)` 安装或清除宿主钩子；
只要本进程持有 Bot 会话（客户端会话 id 必须等于 Bot 的 `session_id`），`hosted(bot)` 就为 true。协调器里没有队列、调度器、
对账、唤醒、验收或结果文件处理。

`list_bots(*, include_deleting=False)` 可以包含尚未完成清理的记录。`get_bot`、`create_bot` 和 `update_bot` 对应注册表辅助函数；
新记录校验通过后，`update_bot` 会把旧工作区的会话元数据重置。`await delete_bot(bot_id, *, cleanup_worktrees=False)` 先把记录标为
`deleting=True`，再尽力停止记录的 worker、按需尽力移除 worktree，删除账本、重置会话元数据并删除 Bot 记录；如果清理中途失败，
记录保持 `deleting=True`，可重试删除。
`unbind_session(workspace, session_id)` 清除绑定到已删除会话的 Bot。

`list_tasks(bot_id)` 与 `get_task(bot_id, task_id)` 读取 Bot 账本。`await dispatch_task(bot_id, title, prompt, *, branch=None,
base_ref=None, permission=None, model=None, effort=None)` 要求 Bot 有 `session_id` 且本进程托管该会话，否则在创建任何东西之前抛
`SendError`（`reason == "offline"`）。它分配 task id、创建 worktree、在其中启动 worker daemon（父会话为 Bot 会话）、保存
`running` 记录，并以 `Client.send(..., direct=True, mode="followup")` 发送任务说明。显式 `permission` 会像 Bot 自身的设置一样
规范化（`auto` 等同于 `full`）。派发失败会尽力清理 daemon、worktree 和记录；
`SendError` 的 `reason == "rejected"` 表示 worker 没有接受这次直接提示。`await update_task(bot_id, task_id, *, status=None,
note=None)` 更新 Bot 拥有的字段并通知变更监听者。`await cancel_task(bot_id, task_id, *, cleanup_worktree=False)` 停止 worker
（daemon 不存在会忽略；其他停止失败会在改状态前抛出）、把任务标为 `cancelled`，并按需移除 worktree（移除失败会记日志，取消仍然成立）。
`await delete_task(bot_id, task_id, *, remove_worktree=False)` 尽力停止 worker、按需尽力移除 worktree、删除记录并返回它。
Bot 记录上的 `max_concurrency` 只是建议值，不会被强制执行。

| 辅助函数 | 结果 |
| --- | --- |
| `get_default_coordinator()` | 当前上下文指定的协调器；没有则使用按需创建的进程级 `BotCoordinator`。 |
| `set_default_coordinator(coordinator)` / `reset_default_coordinator()` | 替换并返回新的进程级协调器，或将它清除；两者均不会关闭原来的实例。 |
| `use_bot_coordinator(coordinator)` | 临时指定上下文内协调器的上下文管理器；传入 `None` 时，该代码块使用进程级默认实例。 |
| `format_worker_prompt(bot, task, worktree)` | 生成初始执行说明字符串。 |
| `read_worker_transcript(task, *, max_messages=60, log_lines=120, store_root=None)` | 尽可能读取实时 daemon 状态、最近保存的消息和日志末尾，返回 `WorkerTranscript`。 |

`WorkerTranscript(daemon_session_id, daemon_status=None, messages=(), log_tail="")` 的 `messages` 是
`WorkerMessage(role, text, tool_calls=(), tool_name="", is_error=False)` 的元组。没有 daemon id 的任务没有对话记录；日志或对话数据
缺失时，对应字段为空。

## zettcode.sdk.errors

继承层次以及各自何时抛出，见[错误与超时](./errors)。

| 类 | 基类 | 额外属性 |
| --- | --- | --- |
| `ZettCodeError` | `Exception` | — |
| `ConfigurationError` | `ZettCodeError`、`ValueError` | — |
| `ClientClosedError` | `ZettCodeError` | — |
| `SessionBusyError` | `ZettCodeError` | — |
| `SessionLockedError` | `ZettCodeError` | — |
| `SessionNotFoundError` | `ZettCodeError`、`LookupError` | — |
| `BotNotFoundError` | `ZettCodeError`、`LookupError` | — |
| `BotTaskNotFoundError` | `ZettCodeError`、`LookupError` | — |
| `WorktreeError` | `ZettCodeError` | — |
| `NothingToDoError` | `ZettCodeError` | — |
| `WorkspaceConflictError` | `ZettCodeError` | — |
| `DaemonStartError` | `ZettCodeError` | `log` |
| `SendError` | `ZettCodeError` | `reason` |
| `RunError` | `ZettCodeError` | `retryable`、`partial_text` |
| `RunTimeoutError` | `RunError`、`TimeoutError` | `seconds` |

## 类型标注里可能用到的类型

```python
from zettcode.sdk import Client, Session, RunStream, RunResult
from zettcode.sdk.events import AnyEvent
from zettcode.sdk.handlers import ApprovalHandler, QuestionHandler
from zettcode.sdk.types import ModelInfo, SessionInfo, Message, ContextReport
```

包带有 `py.typed` 标记，所以类型检查器会读取这些标注。
