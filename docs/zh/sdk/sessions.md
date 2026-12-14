---
title: 会话
---

# 会话

会话就是一段已保存的对话。本页讲怎么找到它们、在它们之间切换、读取其中的内容，以及对一段对话的各种操作：重命名、分叉、导出、压缩、度量和恢复。

## 模型

`client.session` 是当前对话。新建的 client 从一段空对话开始。`client.sessions` 是工作区里已保存内容的集合。`Session` 是个轻量句柄：它只持有一个 id，具体工作交给 client 去做。

```python
import zettcode.sdk as zc

async with zc.Client(".") as client:
    session = client.session
    print(session.id, session.title, session.current)
    print(session.path)  # the file the conversation is stored in
```

会话以终端自己的格式写在同一个存储里。在代码里开始的对话可以在终端里用 `/resume` 继续，在终端里开始的也可以在这里继续。

会话在它的第一个请求发出时才写入磁盘。在那之前它只存在于内存里，所以对一个全新的会话调用 `history()` 会抛出 `SessionNotFoundError`。

## 找到会话

```python
async with zc.Client(".") as client:
    for info in await client.sessions.list(limit=10):
        print(info.id[:8], f"{info.updated_at:%Y-%m-%d %H:%M}", info.title or "(untitled)")
```

`list()` 返回 `SessionInfo(id, title, created_at, updated_at)`，最近活跃的在前。`limit` 默认 20，必须是正整数。

| 调用 | 作用 |
| --- | --- |
| `await client.sessions.list(limit=20)` | 列出这个工作区已保存的会话。 |
| `client.sessions.new()` | 开始一段空对话并设为当前。 |
| `await client.sessions.open(id)` | 继续一段已保存的对话并设为当前。 |
| `await client.sessions.latest()` | 继续最近活跃的那段，没有则返回 `None`。 |
| `await client.sessions.history_of(id, *, workspace=None, full=True)` | 按 id 读取任意已存储会话的消息，不会把它设为当前会话，也不会取它的锁。 |
| `await client.sessions.read_history(source, *, before=None)` | 读取原生会话的快照或一页外部历史，不打开会话。 |
| `client.sessions.stamp(id, *, workspace=None)` | 一个值，已存储会话的文件一变它就变(只需一次 `stat`)，没有文件时为 `None`；轮询它，只在它变了之后才读对话。 |
| `client.sessions.open_elsewhere(id, *, workspace=None)` | 是否有某个进程正打开着这个已存储会话(也就是持有它的锁)；只是一个快照。 |
| `Client(resume=id)` | 让 client 从一段已保存的对话开始。 |

id 不存在、读不出来或会指向存储之外时，`open()` 会抛出 `SessionNotFoundError`。如果配置里仍有该会话上次用的模型，它就在那个模型上继续。

```python
async with zc.Client(".") as client:
    session = await client.sessions.latest()
    if session is None:
        session = client.session  # nothing stored; start fresh
    result = await session.prompt("where did we leave off?")
```

## 在对话之间切换

client 转去别的对话时，句柄依然有效。下一次需要某个会话的调用会让它重新成为当前，带着它自己的历史和用量。

```python
async with zc.Client(".") as client:
    review = client.session
    await review.prompt("review the parser")

    feature = client.sessions.new()
    await feature.prompt("sketch a design for caching")

    await review.prompt("one more point on the parser")  # back to the first
    print(review.usage.total_tokens, feature.usage.total_tokens)
```

run 进行期间切换会被拒绝，抛出 `SessionBusyError`：一个 client 同一时刻只做一件事。

## 读取历史

```python
messages = await client.session.history()
for message in messages:
    print(f"{message.role:>9}: {message.text[:80]!r}")
```

`history()` 返回模型正在使用的消息:如果有压缩摘要则摘要在最前,然后是它之后的内容。`history(full=True)` 则返回当前分支上按写入原样的整段对话:被压缩折叠掉的消息都在,每个摘要作为一条 `summary` 消息出现在压缩发生的位置;客户端重新打开会话时显示的是这一份。它不含系统消息和旁路提问;用户消息显示的是人输入的原文,而不是 `@` 引用附加在后面的说明。读取不需要锁,所以对另一个进程打开着的会话也能用。

| `Message` 字段 | 含义 |
| --- | --- |
| `role` | `user`、`assistant` 或 `tool`;压缩后代替较早消息的那段文字为 `summary`,不是任何人输入的。 |
| `text` | 说了什么。 |
| `tool_calls` | 对 assistant 消息，是一组 `ToolCallInfo(id, name, arguments)`。 |
| `tool_call_id`、`tool_name`、`ok` | 对 tool 消息，是它回应的调用、工具名，以及是否成功。 |
| `images` | 消息带了多少张图片。 |

### 不打开会话，读取它的历史

从 `zettcode.sdk.history` 导入 `HistorySource(session_id, workspace=None, harness="zettcode")`，传给 `client.sessions.read_history()`。省略 `workspace` 时使用 client 的工作区。读外部会话时，指定记录中的 harness ID（例如 `claude-code`），并使用 ZettCode 的会话 ID，而不是厂商的恢复句柄。

- `NativeHistory.messages` 包含原生会话当前分支上的消息，包括已压缩的旧消息。原生历史不接受 `before`。
- `HistoryPage.events` 是按时间顺序排列的一页外部事件。如果 `page.older` 不是 `None`，用同一个来源再读一次，传入 `before=page.older`。一轮对话、一次工具调用及其结果都可能跨页。事件类型和载荷字段见 `zettcode.sdk.external_history.HistoryEvent`。

两种结果类型都可以从 `zettcode.sdk.history` 导入。读取不会切换当前会话，也不会恢复 daemon 或厂商会话。

### 还原 agent 做过什么

```python
for message in await session.history():
    for call in message.tool_calls:
        print("called", call.name, call.arguments)
    if message.role == "tool" and not message.ok:
        print("failed:", message.tool_name, message.text[:120])
```

## 标题

```python
await session.rename("Parser refactor")  # returns the title as stored (trimmed)
title = await session.name_it()  # asks the model, unless it already has one
print(session.title)
```

`rename` 对空白或过长的标题抛出 `ValueError`。`name_it` 不动已有的标题，没有对话可命名时返回 `None`。

## 分叉

`fork()` 把对话的上下文复制到一个新会话并返回它。原会话保持原样，两者互不影响。

```python
base = client.session
await base.prompt("read the project and tell me its structure")

attempt_a = await base.fork()
await attempt_a.prompt("refactor with dataclasses")

attempt_b = await base.fork()
await attempt_b.prompt("refactor with attrs")
```

这是从同一份理解出发尝试两种做法的方式。分叉得到的上下文就是模型手上的那一份，所以已压缩的对话分叉出来也是已压缩的。对空会话分叉会抛出 `SessionNotFoundError`。

## 回退 {#rewinding}

历史很长时，使用 `await session.nodes_page(cursor=None, limit=50)`，不要先调用 `tree()`。
返回冻结的 `NodePage`：`nodes: tuple[TreeNode, ...]` 按文件时间顺序排列，`cursor: NodeCursor | None`
指向更早一页。首次只读最近一页，需要时再向前加载。冻结的 `NodeCursor` 包含 `session_id: str` 和
`offset: int`，表示不包含该位置的字节边界；不能交给另一个会话使用，后续追加的消息也不会进入旧游标的分页。
`None` 表示没有更早的记录。每页允许 1–200 条可见消息，排除 SYSTEM/AGENT 指令。每次调用最多读取三页原始
记录来补足数量，因此不足一页甚至空 `nodes` 仍可能带非空游标；应按游标继续加载，不能用行数判断读完。
空行、会话头、head 选择和压缩记录会跳过；所有分支的
原始消息都可读取，包括被压缩的旧消息和旁路消息。未写入或空文件返回空页，不检查会话头，也不完整读取会话。
损坏的最后一条记录会容忍；更早的损坏在读到时才报错。游标用于只追加的文件，文件替换或缩短后请重新打开。

分页中的 `message` 最多包含 160 字符预览，不携带完整工具结果、图片或工具调用参数。`active=None` 表示未知
（没有扫描分支）；`in_context` 表示可重放性，不是当前分支成员关系。确认时使用 `await session.node(message_id)`
取得原始 `TreeNode | None`；它可以完整解析日志，但只解码所选消息。`nodes_page()` 和 `node()` 不激活或修改
会话，不需要锁；读取或游标错误抛 `SessionNotFoundError`，client 关闭后抛 `ClientClosedError`。
终端面板打开时最多读取三页 SDK 分页；没有用户提问但仍有游标时，不选中任何行，提示按 Up 加载更早历史。
只有读完才提示没有用户提问。SDK 分页仍为其他调用方保留对话角色和旁路消息；终端对每批结果过滤，
只显示 `role="user"` 且 `in_context=True` 的节点，包括旧分支和被压缩的提问。助手、工具、未知角色和旁路消息均不显示。
过滤后没有提问不代表游标已读完。确认后回到提问之前，可以完整重放分支。
`NodePage` 和 `NodeCursor` 从 `zettcode.sdk`
和 `zettcode.sdk.session` 导出。

`tree()` 按文件顺序返回所有原始消息节点，包括旧分支，不需要锁。尚未写入的新会话返回 `[]`；文件损坏或
无法读取时抛 `SessionNotFoundError`。

```python
nodes = await session.tree()
prompts = [node for node in nodes if node.in_context and node.message and node.message.role == "user"]
selected = prompts[-1]
await session.rewind(selected.parent_id)
await session.prompt(selected.message.text + " 换一种思路试试。")
```

`rewind(message_id)` 选定这个节点**之后**的上下文；传用户提问的 `parent_id` 就回到提问之前，传 `None`
则回到空起点。会话 id 不变，所有分支和压缩摘要保留，即使不再发提问，选择也会保存。只有边界在所选祖先链上
的摘要才生效。文件修改和 shell 操作不会撤销。改变位置时返回 `True`；已在该位置（包括空起点）时返回 `False`，
不再追加 head 记录或重新安装上下文。终端 `/rewind` 只接受用户提问；SDK 仍接受任意原始节点边界（需要通过工具安全检查），不管理输入框草稿。

冻结的 `TreeNode`（也从 `zettcode.sdk.TreeNode` 导出）包含 `id: str`、`parent_id: str | None`、
`message: Message | None`（`tree()`、`node()` 和 `nodes_page()` 都隐藏 SYSTEM/AGENT 指令；
`tree()` 和 `node()` 保留节点但令 `message=None`，分页则排除这些节点，返回有界对话预览）、`active: bool | None`（`tree()` 表示
是否在所选祖先链上，分页和 `node()` 中未知）和
`in_context: bool`（原始消息的 `include_in_messages` 标记；构造时默认 `True`），以及
`created_at: datetime | None`（已存储消息的 UTC 创建时间；构造时不传时间戳则默认 `None`）。`/btw`、recap 等旁路请求的
`in_context=False`，不是可编辑的对话提问。
`rewind()` 对未知 id、没有已存储内容的会话、不完整或错误的工具批次边界抛 `ValueError`；激活时无法读取会话抛
`SessionNotFoundError`，运行中抛 `SessionBusyError`，会话被其他进程占用时抛 `SessionLockedError`，
client 关闭后抛 `ClientClosedError`。
文件操作失败可能抛 `OSError`。`tree()` 在 client 关闭后也抛 `ClientClosedError`。

## 导出

```python
path = await session.export("reports/refactor.html")
print(path)  # absolute path that was written
```

对话被写成单个 HTML 页面，渲染得和终端里显示的一样，旁边还附上下一轮会发出的请求。不给路径时，文件是工作区里的 `zettcode-<id8>.html`。相对路径从工作目录算起，而 client 打开期间工作目录就是工作区。没有任何已保存内容的会话会抛出 `ValueError`。

## 度量上下文

```python
report = await session.context()
if report is not None:
    print(f"{report.used:,} / {report.window:,} tokens ({report.fraction:.0%}), {report.free:,} free")
    for share in report.shares:
        print(f"  {share.name:<20} {share.tokens:>8,}  ({share.items} items)")
```

`context()` 在第一次回复之前返回 `None`。来源依次是 `System prompt`、`Environment notes`、`Tool schemas`、`User messages`、`Assistant messages`、`Tool output` 和 `Compaction summary`；只显示非空的。

| `ContextReport` 字段 | 含义 |
| --- | --- |
| `window` | 模型能承载的 token 数。 |
| `used` | 下一个请求带的 token 数：供应商给了就用它的计数，否则用分词器的。 |
| `from_provider` | `used` 是否为供应商的计数。 |
| `measured_by` | `shares` 背后的计数器。 |
| `partial` | 为 `True` 表示有一部分尚无法度量，所以 `used` 偏低。 |
| `free`、`fraction` | 派生值：剩余 token 数，以及占用比例。 |

### 窗口满之前压缩

```python
report = await session.context()
if report and report.fraction > 0.7:
    done = await session.compact()
    if done is not None:
        print(f"folded {done.compressed} messages into a summary, kept {done.kept}")
```

`compact()` 立即总结对话较早的部分，不增加一轮。它返回 `Compaction(summary, compressed, kept)`；没有值得折叠的内容时返回 `None`；对话已经压缩到最新消息时抛出 `NothingToDoError`。agent 也会在模型的 `compact_percent` 处自动压缩；手动调用用于想更早压缩的时候。

每个来源的含义，见[上下文与 Token 用量](/zh/guide/config/context-and-usage)。

## 恢复被中断的请求

请求可能被半路打断：超时、崩溃、断线，或终端里按了 Ctrl-C。对话保留了那之前的一切，SDK 可以从停下的地方接着做。

```python
info = await session.resumable()
if info is not None:
    print(info.kind, "-", info.description)
    result = await session.resume()
```

`resumable()` 只读取，不写入，也不调用模型。对话没有被中断时返回 `None`。`ResumeInfo.kind` 是下列之一：

| 类型 | 含义 |
| --- | --- |
| `call_model` | 历史已就绪，可以做下一次模型调用；不会添加任何东西。 |
| `recover_tools` | 停下时工具正在运行。每个缺失的结果都会补上，写明该工具被中断，可能运行过也可能没有。**工具绝不会自动重跑**，因为没有任何信息说明它的效果是否已经发生。 |
| `retry_response` | 一次回复被故障截断；会要求模型重新开始它。 |
| `continue_response` | 一次回复达到输出上限；会要求模型从停下的地方继续。 |

`resume()` 等待结果；`resume_stream()` 返回一个可迭代的 run，参数 `on_approval`、`on_question`、`on_event`、`timeout`、`keep_events` 与 `prompt` 相同。没有可接续的内容时两者都抛出 `NothingToDoError`，并说明原因。

### 重试超时的 run

```python
from zettcode.sdk.errors import RunTimeoutError

try:
    result = await session.prompt("migrate the schema", timeout=300)
except RunTimeoutError:
    result = await session.resume(timeout=300)
```

## 锁

会话被打开它的进程锁定。别的进程可以读取，但不能修改。

```python
if session.locked:
    print("open in another process; reading only")
    messages = await session.history()  # fine
else:
    await session.prompt("...")
```

在被锁定的会话上运行、重命名、压缩和恢复，会抛出 `SessionLockedError`。如果终端正开着某段对话，SDK 可以读它但不能往里加东西，反过来也是如此。

## 自我压缩

自我压缩是由模型自己决定何时压缩上下文:请求开始时提供这个工具,模型认为细节不再需要时就会请求。它有一个配置默认值
(`[compaction] self`),以及每个会话自己的选择。终端在 `/plugins` 里编辑默认值;在代码里,会话的选择是一个属性和一个方法:

```python
async with zc.Client(".") as client:
    print(client.self_compaction)  # 这个会话当前是否生效
    print(client.self_compaction_choice)  # True、False,或 None 表示跟随默认值
    client.use_self_compaction(True)  # 这个会话允许模型自己压缩
    client.use_self_compaction(None)  # 重新跟随配置
```

选择会写进会话,重启后仍在;它从下一次请求开始生效,因为工具是在请求开始时提供的。`OSError` 表示选择没能写入,当前生效的
选择不变。

## 会话里存了什么

`await client.session_stats()` 是对话在存储里的一面:文件里有多少条目、被计费了多少次回复,以及这些回复花掉的 token 和
缓存占比。这就是终端 `/resume` 的列,只在文件变过时重读。见[用量与体检](./usage)。

```python
async with zc.Client(".") as client:
    for stats in await client.session_stats([client.session.id]):
        print(stats.entries, stats.input_tokens, stats.cache_share)
```

## `Session` API 汇总

| 成员 | 类别 | 作用 |
| --- | --- | --- |
| `id`、`title`、`usage`、`path`、`current`、`locked` | 属性 | 身份与状态。 |
| `prompt`、`stream`、`run` | 方法 | [运行 prompt](./running)。 |
| `ask(question)` | 异步 | 不往对话里添加内容的旁路提问。 |
| `ask_stream(question)` | 同步 | 同样的旁路提问,以流的形式返回,答案可以边写边显示。 |
| `steer(message)` | 同步 | 向进行中的请求发一条消息。 |
| `history(full=False)` | 异步 | 模型使用的消息;`full=True` 时为整段对话。 |
| `rename(title)`、`name_it()` | 异步 | 给它起名字。 |
| `fork()` | 异步 | 把上下文复制到新会话。 |
| `tree()` | 异步 | 所有分支的原始节点，返回 `TreeNode`；尚未写入时为 `[]`。 |
| `rewind(message_id)` | 异步 | 在本会话中选定节点之后；`None` 表示空起点。 |
| `export(path)` | 异步 | 写出 HTML 页面。 |
| `context()`、`compact()` | 异步 | 度量，以及立即总结。 |
| `resumable()`、`resume()`、`resume_stream()` | 异步 / 同步 | 接续被中断的请求。 |
