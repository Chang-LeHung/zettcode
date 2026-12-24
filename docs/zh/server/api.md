---
title: HTTP API 参考
---

# HTTP API 参考

本地工具也可以通过子进程的 [stdio](/zh/server/#stdio) 调用同一套端点。

除非另有说明,每个端点都返回 JSON,失败时都用同一种形状:

```json
{"error": "busy", "message": "A run is already in progress; wait for it or cancel it"}
```

| `error` | 状态码 | 何时 |
| --- | --- | --- |
| `invalid` | 400 / 422 | 设置里的名字不存在;请求体校验失败;命令含有 shell 特殊字符。 |
| `unauthorized` | 401 | token 缺失或不对。 |
| `not_found` | 404 | 没有这个会话、插件命令、Bot 或 Bot 任务。 |
| `unreachable` | 404 | 没有人能收下消息：目标是未知会话，Bot 会话没有在本服务器中打开，或 worker 没有收下派发说明。 |
| `busy` | 409 | 有一轮运行正在进行，或会话正被其他操作占用。 |
| `locked` | 409 | 另一个进程占着这个会话。 |
| `worktree_error` | 409 | Git worktree 操作失败。 |
| `nothing_to_do` | 409 | 没有可继续的中断请求。 |
| `no_model` | 409 | 还没有配置模型,没有可用来运行 prompt 的代理。用 `POST /models` 加一个。 |
| `timeout` | 504 | 运行的截止时间到了。 |
| `run` | 502 | provider 或这次运行失败。 |
| `internal` | 500 | 其他情况;消息来自 SDK。 |

除 `/health` 外,如果启动时给了 token,每个端点都要求 `Authorization: Bearer <token>`。

## 健康检查

| 方法 | 路径 | 返回 |
| --- | --- | --- |
| `GET` | `/health` | `{"status","version","workspace","ready","session","models","busy"}`;唯一不需要 token 的端点。配置模型之前 `ready` 为 false,`session` 为 null。 |
| `GET` | `/` | 名称、版本以及文档和健康检查的路径。 |

## 模型与设置

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `GET` | `/models` | — | `{"models": [{"name","model","context_window","multimodal","efforts","active","compact_percent","web_search","web_search_name","display_model","base_url","api","temperature","can_search","search_name","provider","token_env"}], "current"}`。先列配置文件里的模型，再列插件提供的；`provider` 是插件 host 的名字，文件条目为 null；`token_env` 是插件指定但当时没有设置的环境变量名，否则为 null。配置模型之前也能用，此时 `current` 为 null。 |
| `POST` | `/models` | `{"model", "token"?, "display_model"?, "base_url"?, "anthropic"?, "responses_api"?, "chat"?, "multimodal"?, "temperature"?, "web_search"?, "web_search_name"?, "context_window"?, "compact_percent"?, "reasoning_efforts"?}` | 201,返回新的列表。第一个模型会让服务器变得可用;后续模型供 `PATCH /settings` 选择。写入配置文件,键名与终端 `/config add` 一致。`web_search` 让供应商替模型联网搜索;DeepSeek 模型没有 `anthropic` 时会被拒绝,拼错的键返回 `422`。 |
| `PATCH` | `/models/{name}` | `POST /models` 接受的任意字段 | 新的列表。未给出的键保持不变;没给新 token 就保留旧的。值为 `null` 的键会从条目里删掉(`model` 和 `token` 除外):`"temperature": null` 回到提供商自己的默认值,`"anthropic": null` 把这个标记从文件里删掉,而不是留下 `anthropic = false`。 |
| `DELETE` | `/models/{name}` | — | 剩下的模型。文件里的最后一个条目在插件提供模型时可以删（否则 `400 invalid`：至少要有一个模型可用）；插件提供的模型不在文件里，也不在这里删。 |
| `GET` | `/settings` | — | `{"model","effort","efforts","permission","permissions","harness"}`;改动过压缩点的 `PATCH` 之后还会带 `"unsaved"`(见下)。 |
| `PATCH` | `/settings` | `{"model"?, "effort"?, "permission"?, "harness"?, "compact_percent"?}` | 更改后与 `GET /settings` 相同;至少给一个字段。`permission` 是 `deny`、`ask`、`safe` 或 `full`(`auto` 是 `full` 的旧名,会按 `full` 返回);`harness` 从下一次 prompt 起开启或关闭 just-in-time 工具 harness。`compact_percent` 大于 0、至多 100,从下一次请求起生效并写入配置文件;文件写不进去时,返回里带 `"unsaved": "<原因>"`,改动只在本次运行有效。有 run 在进行时,移动 `compact_percent` 会返回 `409`,其他字段不会。 |
| `GET` | `/plugins` | — | `{"loaded": [...], "failures": [...], "entries": [{"name","origin","required","enabled","failure","setting","switchable","why"}], "triggers": [{"name","scope","state","detail"}]}`：名字、失败原因，以及面板会展示的每一条——其中也包括开关动不了的行（程序离不开的、配置文件攥着的、`[plugins] enabled = false` 下的所有插件），`switchable` 和 `why` 说的就是这些。`origin` 是插件的 entry-point 名字，开关就用它写；`enabled` 说的是**下次启动**是否做它的活；`required` 表示程序离不开它；`setting` 是决定该插件的配置键（`"skills.enabled"`），由 `[plugins] disable` 管的为空。每个插件都会列出，不管有没有加载。`triggers` 是已加载插件注册的每个触发器现在在哪儿，运行时启动之后才有：`scope` 是 `process` 或 `machine`，`state` 是 `pending`、`standby`、`running`、`skipped`、`finished`、`failed` 或 `stopped`，`detail` 说明 `standby`、`skipped` 和 `failed` 的原因——其他状态为空。 |
| `PUT` | `/plugins/{name}` | `{"enabled": true\|false}` | 这个插件，按列表现在显示的样子。运行中的服务器不会加载或卸载任何东西：开关在进程启动时读一次，想立刻生效就重启服务器。装进来的插件记在插件开关文件里，编译进程序的写进服务器的配置文件；本机没有的名字会被拒绝（`400 invalid`）。 |
| `GET` | `/commands` | — | `{"commands": [{"name", "summary", "when_busy", "subcommands", "needs_more"}]}`。可选的 `session_id` 查询参数按指定会话的模式筛选命令和子命令，会话已打开或已保存都可以。不传则用当前会话；目标会话的模式读不到时，按 `general` 筛选。`subcommands` 是命令接受的第一个词；`needs_more` 中的词被菜单选中时只会填入输入框，等补齐后再运行。 |
| `POST` | `/commands/{name}` | `{"argument"?, "session_id"?}` | `{"message", "notification", "prompt", "shown", "markdown", "cache"}`。如果有 `prompt`，客户端用它发下一个 `POST /prompts`，用 `shown` 作为对话里显示的那一行，`cache` 作为缓存模式；`markdown` 在独立视图展示。目标会话优先取请求体里的 `session_id`，其次取查询参数，最后用当前会话。命令仅适用于其他模式时返回 `400 invalid`；有运行在进行时，`when_busy="refuse"` 的命令返回 `409 busy`。 |
| `GET` | `/mentions?query=&limit=50` | — | `{"mentions": [{"token","kind","name","description"}]}`:`@` 能指向的文件、skills 和插件资源。 |
| `POST` | `/doctor` | `{"timeout"?: 30}` | `{"checks": [{"model","model_id","ok","seconds","detail","input_tokens","output_tokens"}]}`:对每个配置的模型各问一个短问题。 |

```bash
curl -X PATCH http://127.0.0.1:3290/settings \
  -H 'content-type: application/json' \
  -d '{"model": "fast", "effort": "low", "permission": "safe"}'
```

模型用 `/models` 列出的名字指定(有条目设了显示名就用显示名)。模型的 token 永远不会返回。

服务器用配置文件里的模型启动 agent：第一条 `POST /models` 写下的条目让 client 就绪并加载插件，之后插件提供的模型会出现在 `GET /models` 里，可以用 `PATCH /settings` 选择。文件里没有任何条目时，所有需要模型的请求都返回 `409 no_model` 和 `POST /models` 的提示。

## Harness 库

用户级的命名 harness 库（shell 里的 `zettcode harness`），所有工作区共用。它不需要模型：还没配置模型时这些接口也能回答。下载必须先看过才保存，所以安装和更新各是两步。预览会下载并检查（不导入、不保存）；保存的那一步带回预览报告的 `commit` 和 `digest`，重新下载该 commit，只有结果就是当初展示的才保存（否则 `400 invalid`）。请求体里有接口不接受的字段是 `422`。

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `GET` | `/harnesses` | — | `{"harnesses": [{"name","origin","commit","state","in_use","repositories": [{"name","version","description","tools","files","error","file_count"}]}]}`。`state` 是 `ok`、`changed`、`missing` 或 `damaged`；`in_use` 表示 `[harness] use` 是否指向它，每次请求时从服务器启动时指定的配置文件读取（`--config`，否则默认文件）。列表很轻：`files` 为空（只给 `file_count`），`state` 也为空，因为回答它要读完 harness 的每个字节；`GET /harnesses/{name}` 两者都有。 |
| `GET` | `/harnesses/{name}` | — | 一个 harness，带 `files`。库里没有这个名字是 `400 invalid`，并列出已有的。 |
| `POST` | `/harnesses/preview` | `{"source", "name"?}` | `{"action","name","source","commit","digest","version","description","tools","banned","files","size","changes","up_to_date","caution","links"}`。`source` 是 `owner/repo`、`owner/repo@ref` 或 GitHub URL；`links` 是 `files` 里每个符号链接及其指向。这是一次可能耗时数分钟的网络调用，整个服务器一次只跑一个下载，别的下载在它运行时开始会得到 `400 invalid`（“等它结束后再试”）。 |
| `POST` | `/harnesses` | `{"source", "name"?, "commit", "digest"}` | 201，返回该 harness。`commit` 是预览报告的 40 位、`digest` 是 64 位十六进制。 |
| `POST` | `/harnesses/{name}/preview` | `{"force"?}` | 同样的结构，用于更新：`changes` 说明会有什么不同，`up_to_date` 表示是否已在 `commit`。安装后被改过的 harness 会被拒绝（`400 invalid`），除非 `force` 为 true。 |
| `PUT` | `/harnesses/{name}` | `{"commit", "digest", "force"?}` | 更新后的 harness。任何对话里有运行在进行时返回 `409 busy`，下载前检查一次，文件真正改动前再检查一次。 |
| `POST` | `/harnesses/{name}/fork` | `{"name"}` | 201，返回副本，副本没有上游。 |
| `DELETE` | `/harnesses/{name}` | — | 剩下的 harness。正在被所有会话使用或正在更新时被拒绝（`400 invalid`）；有运行在进行时返回 `409 busy`。 |

`/harness use` 和 `/harness save` 作用于正在运行的对话，是命令（`POST /commands/harness`）。

## 会话

*当前*会话就是下一次 prompt 继续的对话。服务器启动时是一个新会话。

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `GET` | `/sessions?limit=20` | — | `{"sessions": [{"id","title","created_at","updated_at","current","running","mode","bot_id"}]}`，最近活跃的在前。`running` 为 true 表示该会话里有运行在进行，无论它是当前会话还是已切到后台。 |
| `POST` | `/sessions` | `{"title"?, "pin"?, "mode"?, "bot_id"?}` | 201，返回新会话，结构与列表中的条目相同。新会话成为当前会话，原会话中的运行继续。`pin` 默认 false，`mode` 默认 `general`。 |
| `GET` | `/sessions/current` | — | `{"id","title","locked","usage","mode","bot_id"}`（`CurrentSessionOut`）。 |
| `POST` | `/sessions/{id}/open` | `{"pin"?}`（可省略） | 已打开的会话（`CurrentSessionOut`），成为当前会话；不存在时返回 404。原会话中的运行继续；打开有运行在进行的会话时，连同该运行一起切回。设置 `pin` 后，持有期间即使会话空闲且已切到后台，也保留其槽位。 |
| `DELETE` | `/sessions/{id}` | — | 200 `{"deleted": true}`。永久删除服务器工作区中已保存的原生会话。如果删除的是当前会话，服务器先切换到一个新会话。会话不存在时返回 `404 not_found`，使用中返回 `409 busy`，被另一个进程占用时返回 `409 locked`。 |
| `POST` | `/sessions/{id}/mode` | `{"mode", "bot_id"?}` | 200，返回保存模式后的 `CurrentSessionOut`（普通会话为 `general`，Bot 会话为 `bot`）。不传 `bot_id` 会清除它。会话不存在时返回 `404 not_found`，被另一个进程占用时返回 `409 locked`。模式或 Bot ID 的值无效时返回 `400 invalid`，请求体校验失败时返回 `422 invalid`。 |
| `POST` | `/sessions/current/rename` | `{"title"}` | 重命名后的会话。 |
| `POST` | `/sessions/current/name` | — | 让模型给对话命名,返回新名字。 |
| `POST` | `/sessions/current/fork` | — | 新会话,延续这个对话的上下文。 |
| `POST` | `/sessions/current/compact` | — | `{"applied","summary","compressed","kept"}`;没有可折叠内容时 `applied:false`。 |
| `GET` | `/sessions/current/context` | — | `{"window","used","measured_by","shares","partial","from_provider"}`,测量前为 `null`。 |
| `GET` | `/sessions/current/history` | `?full=true`(可选) | `{"messages": [{"role","text","tool_calls","ok","images"}]}`:模型正在使用的消息;带 `full=true` 时返回整段对话,每次压缩的摘要(角色 `summary`)出现在压缩发生的位置。 |
| `GET` | `/sessions/current/export` | — | 对话导出成独立的 HTML 页面(`text/html`,按下载处理)。 |
| `POST` | `/sessions/current/ask` | `{"question","timeout"?}` | `{"answer"}`;在旁边回答,不进入对话。运行进行中返回 409。 |
| `POST` | `/sessions/current/ask/stream` | `{"question","timeout"?}` | 同样的旁路提问,答案以流的形式返回,帧的格式与 `/prompts` 相同:先是 `text_delta` 事件,再是 `result`(出错是 `error`,被 `/runs/cancel` 停止是 `cancelled`)。回答期间这个提问占用运行位。运行进行中返回 409。 |
| `GET` | `/sessions/current/stats` | — | `{"id","entries","requests","input_tokens","output_tokens","cache_read_tokens","reasoning_tokens","total_tokens","cache_share","cache_reported"}`,还没存任何东西时为 `null`:即 `/resume` 的一行。 |
| `GET` | `/sessions/stats?ids=a,b` | — | 指定会话的 `{"stats": [...]}`,形状相同;最多 200 个 id。 |
| `GET` | `/sessions/current/self-compaction` | — | `{"choice": true\|false\|null, "effective": bool}` |
| `PUT` | `/sessions/current/self-compaction` | `{"choice": true\|false\|null}` | 保存到会话后的同样结构;从下一次请求起生效。 |
| `GET` | `/usage` | — | 当前会话的累计用量。 |
| `GET` | `/usage/ledger` | — | `{"sessions", "models", "days", "total"}`:工作区花了多少,和终端 `/usage` 页面一致。 |

`usage` 是会话的累计值:

```json
{"input_tokens": 1200, "output_tokens": 340, "cache_read_tokens": 800, "cache_write_tokens": 0,
 "reasoning_tokens": 0, "seconds": 4.2, "requests": 3, "context_tokens": 1540, "cache_reported": true}
```

`cache_share` 在没有输入、或 provider 没报告缓存读取时为 `null`；`cache_reported` 区分这两种情况，后者为 `false`。客户端若自己用计数相除，应在它为 `false` 时停下，像终端那样干脆不显示这一项。

## Bots

还没配置模型时，也可以访问 Bot 注册表和任务账本。角色模板来自已加载的插件，因此服务器就绪前，`/bot-roles` 返回空列表。

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `GET` | `/bot-roles` | — | 200 `{"roles": [{"name","title","description","default_worker_permission","default_max_concurrency"}]}`。 |
| `GET` | `/bots` | — | 200 `{"bots": [BotOut, ...]}`，包含尚未完成删除的 Bot。 |
| `POST` | `/bots` | `{"name", "workspace"?, "bot_id"?, "role"?, "session_id"?, "worker_permission"?, "max_concurrency"?, "model"?, "effort"?, "custom_prompt"?, "base_branch"?, "pinned"?}` | 201 `BotOut`。`workspace` 默认为服务器工作区，`role` 默认为 `orchestrator`，`worker_permission` 默认为 `full`，`max_concurrency` 默认为 5（允许 1–32），`custom_prompt` 默认为空字符串，`pinned` 默认为 false。不传 `bot_id` 时根据 `name` 生成；创建时要绑定 `session_id`，就必须显式提供 `bot_id`。 |
| `GET` | `/bots/{bot_id}` | — | 200 `BotOut`，即使 `deleting` 为 true 也能读取。 |
| `PATCH` | `/bots/{bot_id}` | `POST /bots` 接受的字段（除 `bot_id` 外），均可省略 | 200 `BotOut`。未传的字段保持不变；显式传入 `null` 可清除 `session_id`、`model`、`effort` 或 `base_branch`。更换工作区时，如果没有显式绑定会话，则清除旧的绑定。 |
| `DELETE` | `/bots/{bot_id}` | — | 200，返回已移除的 `BotOut`，其中任务计数取自删除前。先把 Bot 标为 `deleting`，尽力停止其 worker，移除任务账本和注册记录；若还要删除任务 worktree，设置查询参数 `cleanup_worktrees=true`（默认 false；移除失败只记日志，不阻止删除）。 |
| `GET` | `/bots/{bot_id}/tasks` | — | 200 `{"bot_id", "counts", "tasks": [BotTaskOut, ...]}`。可选的 `status` 查询参数只筛选 `tasks`，不影响 `counts`；`counts` 由该 Bot 的任务记录汇总（`running`、`completed`、`failed`、`cancelled`、`total`）。 |
| `POST` | `/bots/{bot_id}/tasks` | `{"title", "prompt", "branch"?, "base_ref"?, "permission"?, "model"?, "effort"?}` | 201 `BotTaskOut`，状态为 `running`。通过本服务器中已打开的 Bot 会话派发：分配 task id、创建 worktree 与 worker daemon、记录任务并发送执行说明。空标题或空提示词返回 `422 invalid`，只有空白的标题或提示词返回 `400 invalid`；Bot 没有会话或会话没有在这里打开返回 `404 unreachable`；无法创建 Git worktree 返回 `409 worktree_error`。 |
| `GET` | `/bots/{bot_id}/tasks/{task_id}` | — | 200 `BotTaskOut`。 |
| `PATCH` | `/bots/{bot_id}/tasks/{task_id}` | `{"status"?, "note"?}`（至少一个） | 200 `BotTaskOut`，由 Bot 记录自己的结果。`status` 为 `running`、`completed`、`failed` 或 `cancelled`；`note` 是字符串（`""` 清空）。显式 `null`、未知字段或四种状态以外的值返回 `422 invalid`；空 JSON 对象（`{}`）返回 `400 invalid`。 |
| `DELETE` | `/bots/{bot_id}/tasks/{task_id}` | — | 200，返回被移除的 `BotTaskOut`。尽力停止其 worker 并删除记录；设置查询参数 `remove_worktree=true` 可同时移除 worktree（默认 false）。 |
| `POST` | `/bots/{bot_id}/tasks/{task_id}/cancel` | `{"cleanup_worktree"?}`（可省略） | 200 `BotTaskOut`，状态为 `cancelled`。停止其 worker daemon（daemon 不存在会忽略；其他停止失败会返回错误——daemon 无法停止时 `400 invalid`，其余 `500 internal`——任务保持不变），把任务标为已取消；`cleanup_worktree` 为 true 时移除 worktree（默认 false），移除失败只记日志，不在响应中报告。 |

`BotOut` 包含 `bot_id`、`name`、`workspace`（路径字符串）、`role`、`session_id`、`worker_permission`、
`max_concurrency`、`model`、`effort`、`custom_prompt`、`base_branch`、`pinned`、`deleting`、`created_at`、
`updated_at` 和 `counts`。`session_id`、`model`、`effort`、`base_branch` 可以是 `null`。`counts` 中的
`running`、`completed`、`failed`、`cancelled` 和 `total` 均为整数。

`BotTaskOut` 包含 `task_id`、`bot_id`、`title`、`prompt`、`status`、`note`、`branch`、`base_ref`、
`worktree_path`、`daemon_session_id`、`permission`、`model`、`effort`、`created_at` 和 `updated_at`。`status` 为
`running`、`completed`、`failed` 或 `cancelled`。`base_ref`、`worktree_path`、`daemon_session_id`、`permission`、`model` 和
`effort` 可以是 `null`；`branch` 和 `note` 是字符串。Bot 和任务的时间字段均为 Unix 时间戳（秒）。权限为 `deny`、`ask`、
`safe` 或 `full`；请求体也接受 `auto`，等同于 `full`。

Bot 或任务不存在时返回 `404 not_found`。请求校验失败时返回 `422 invalid`；操作被拒绝时返回 `400 invalid`，
例如只有空白的标题或提示词、绑定会话的模式、所属 Bot ID 或工作区不匹配，或任务更新没有提供任何字段。非法任务状态、
任务更新中的显式 `null`、必填字段为空以及未知请求体字段都会在 schema 校验阶段返回 `422 invalid`。派发要求 Bot 会话在本服务器中
打开，否则返回 `404 unreachable`。如果 Bot 删除已经开始却未能完成，`GET /bots` 和 `GET /bots/{bot_id}` 仍能看到 `deleting: true`
的记录：移除任务账本失败返回 `400 invalid`，注册表失败返回 `500 internal`。此时编辑和任务端点都把该 Bot 视为不可用，返回
`404 not_found`。再次发送 `DELETE` 可继续完成删除。

## 运行

| 方法 | 路径 | 请求体 | 返回 |
| --- | --- | --- | --- |
| `POST` | `/prompts` | `PromptRequest` | `text/event-stream`:运行的事件,最后是 `result`、`error` 或 `cancelled`。 |
| `POST` | `/runs/resume` | `RunOptions` | 同样的流,继续被中断的请求。 |
| `GET` | `/runs/current` | — | `{"running", "pending"}`:当前会话里是否有运行在跑、它在等什么。 |
| `GET` | `/messages` | — | `{"messages": [{"id","sender_id","sender","text","via","hops"}]}`:其他会话发给当前会话、还没回答的消息,最早的在前。 |
| `POST` | `/messages/{id}` | — | `text/event-stream`,帧与 `/prompts` 相同:把这条消息当一轮来回答。它不在等待时返回 404。 |
| `POST` | `/sessions/current/send` | `{"to","text","mode"?}` | `{"to","disposition"}`:给另一个 ZettCode 会话(handle 或 id)发消息,内容视为读者本人所写。`mode` 为 `steer`（默认：交给对方正在运行的请求）或 `followup`（等那次请求结束）；`disposition` 为 `started`、`steered` 或 `queued`。没有人能收到时返回 404 `unreachable`。 |
| `GET` | `/runs/resumable` | — | `{"resumable","kind","description"}` |
| `POST` | `/runs/approvals` | `{"call_id","approve","remember"?}` | `{"resolved"}`,运行是否正在等这个调用。 |
| `POST` | `/runs/questions` | `{"call_id","answer"}` | `{"resolved"}`;`"answer": null` 表示拒绝回答。 |
| `POST` | `/runs/steer` | `{"text", "images"?, "mentions"?}` | `{"steered", "text"}`：没有运行接收时 `steered` 为 false；`text` 是随后 `steered` 事件带的文字（带图片或 `@` 引用的消息，按构造后的文字报告），没有收下时为 null。 |
| `POST` | `/runs/cancel` | — | `{"cancelled"}`,是否有运行被停止。 |

`RunOptions`:

```json
{
  "approvals": {"mode": "deny", "commands": []},
  "questions": "decline",
  "timeout": null,
  "answer_timeout": 300,
  "keep_events": false
}
```

| 字段 | 含义 |
| --- | --- |
| `approvals.mode` | `deny`(默认)拒绝所有 shell 命令,`auto` 全部批准,`commands` 只批准 `commands` 里的,`ask` 把每条命令交给客户端。 |
| `approvals.commands` | 例如 `"git status"`、`"pytest"`。命令等于其一或者在其后接参数才算匹配;含有 `;`、`|`、`&`、`$`、换行等 shell 字符的一律不匹配,所以 `git status; rm -rf ~` 不等于 `git status`。 |
| `questions` | `decline`(默认)告诉模型没人在;`ask` 把问题发到流里并一直等待回答。 |
| `timeout` | 整轮运行最多多少秒,或 `null`。 |
| `answer_timeout` | `ask` 的审批等待客户端多少秒,超时后取安全默认值(拒绝)。问题没有超时,会一直等回答。 |
| `keep_events` | 最终 `result` 里也保留所有事件。 |

`PromptRequest` 额外有:

| 字段 | 含义 |
| --- | --- |
| `text` | prompt;必填且不能为空。 |
| `images` | `[{"data": "<base64>", "media_type": "image/png"}]`,给接受图片的模型。 |
| `mentions` | 解析文本里的 `@path` 引用,和终端一致;默认 true。 |

::: tip 无法运行的 prompt 是状态码
无法运行的请求体 —— 规则拒绝匹配的命令、不是 base64 的图片 —— 在流打开之前就返回 400。事件开始之后才失败的,
是一个 `error` 帧:那时状态行已经发出去了。
:::
