# 网页网关

`zettcode gateway` 提供浏览器界面，用于管理机器人、群聊、日志、模型配置、用量指标和实时会话关系图。终端留在代码所在机器上，你可以从浏览器、桌面窗口或手机随时查看与操控。

## 启动与停止

```bash
zettcode gateway                 # 前台运行，Ctrl-C 退出
zettcode gateway start           # 后台启动并打印地址
zettcode gateway stop            # 停止运行中的网关
zettcode gateway restart         # 沿用原参数重启（传入新参数可覆盖）
zettcode restart all             # 按顺序重启 broker、网关以及已运行或已配置的 IM hub（亦支持 start、stop、broker、gateway、hub）
```

默认监听 `127.0.0.1:8765`（用 `--host` 和 `--port` 修改）。`start` 将日志写入 `~/.zettcode/gateway/gateway.log`（或 `--directory`），待服务响应后返回。

## 登录与访问控制 {#signing-in-and-who-may-use-it}

| 参数 / 环境变量 | 行为 |
| --- | --- |
| *（无 token）* | 免登录，仅监听本机回环地址。 |
| `--token`、`$ZETTCODE_GATEWAY_TOKEN` | 首次输入 token 后写入 30 天会话 cookie。 |
| `--host 0.0.0.0` | 必须设置 `--token`。页面为明文 HTTP，公网或不可信网络请前置 TLS。 |
| `--read-token` | 只读 token（可看不可改），必须与完整权限 `--token` 同时配置。 |
| `-r`、`--root DIR` | 限制机器人/daemon 可启动的目录范围。 |
| `--no-full` | 禁止 `full` shell 权限，并禁止一切外部机器人：外部引擎 Bot（Codex、Claude Code、AGY）与插件厂商 Bot（Gemini）。 |

桌面端和安卓端直接在网关自身 origin 加载页面，无需额外配置 CORS 或 token。

## 网页功能

- **会话与新建机器人：** 查看机器人私聊和群聊。点 **新建机器人**，选择后端（ZettCode、内置外部引擎 Codex / Claude Code / AGY，或安装 `zettcode[code-agents]` 后的 Gemini）、名称和模型。访问本地文件的后端需选择工作区和 shell 权限；外部引擎 Bot 需选择工作区并使用该引擎自己的权限模式。可选填 **系统提示词**（创建时固定）。创建后在对话中发出第一条消息；停止机器人不会丢失历史记录。
  - ZettCode 机器人选 **Shell 权限 → 先审批** 时，命令审批会路由到同一 broker 上的[终端 **Needs you** 侧栏](/zh/guide/multi-agent/daemons#daemon-choices)（无法在浏览器中审批）。可单次放行或直接升级 shell 权限；无监听终端时自动拒绝。默认为 **沙箱**，**重启** 保持原级别。
  - 使用视觉模型的 ZettCode 机器人支持每条消息附带最多 4 张图片（单张 ≤ 4 MiB，合计 ≤ 8 MiB）。外部机器人仅支持文本。broker 不存储图片内容。
- **配置 → 模型：** 增删改 `~/.zettcode/config.toml` 中的模型。API 密钥只写不读，永不回显。
- **日志：** 按回合与工具调用结构化展示 daemon 日志，支持按工具和错误筛选。
- **仪表盘：** 汇总请求数、token 用量、缓存命中率、daemon 上下文占用及群用量；外部引擎 daemon 的统计来自其 daemon 记录。可在群聊中直接重启已停止的 daemon。
- **[关系图](#the-graph)：** 监控实时会话流量并回放历史消息。

已有终端会话和普通 daemon 仍会出现在 **关系图** 中并继续在终端使用，不会被自动转为网关机器人。

### 外部引擎 Bot（Codex、Claude Code、AGY）

外部引擎 Bot 已内置，无需安装插件。**新建机器人 → 后端** 列出已安装的引擎；当前平台无法托管的引擎（例如 Windows 上的 Codex 或 AGY）会显示为不可用并给出提示，不能创建。

- **权限：** 各引擎使用自己的模式而非 ZettCode shell 级别——Claude Code **Deny / Auto**（默认 Auto）、Codex **Read-only / Workspace write**（macOS / Linux 默认 Workspace write，提权采用 **Approve for me**）、AGY **Auto**。浏览器无法放宽；`--no-full` 同时禁止创建与重启。
- **模型：** 选择器按所选工作区加载引擎模型目录（需先选择工作区；探测失败时回退到适配器的静态模型）。**默认** 沿用引擎自身的模型配置；ZettCode 不会用原生 `[[models]]` 列表校验厂商模型 ID。
- **Plan 模式：** `POST /api/daemons` 接受 `collaboration_mode` 为 `default` 或 `plan`（Codex）；新建机器人表单尚未提供该项，因此在表单中创建的 Bot 使用 daemon 默认值。
- **重启：** **重启** 会在同一对话上恢复，并保留引擎、权限、模型、推理强度与 Plan 模式。尚未产生首轮对话就停止的 Bot 没有可继续的历史，会返回 `nothing_to_resume`。
- **历史：** 会话读取该工作区与会话的 ZettCode 本地外部日志，流式回答增量合并为一条消息。网关观察时运行中的轮次会实时显示。引擎会话不提供图片。
- **审批：** 引擎 Bot 的实时提权与提问会发往已连接终端的 [**Needs you**](/zh/guide/multi-agent/daemons#daemon-choices) 侧栏，详见[后台外部引擎](/zh/guide/external-harnesses/background)；浏览器中无法审批。外部引擎审批提供 **Deny / Allow once / Full access**，且仅作用于该 Bot 的 daemon 连接。
- **群聊：** 已列出的引擎 Bot 可在建群时添加（选择器只列出在线 Bot）或通过 **邀请** 加入；在线时接收群消息，并通过该引擎的消息工具回复（Codex 提供 broker 消息工具；Claude Code 与 AGY 视适配器支持而定）。
- **用量：** 仪表盘与 `/api/usage` 从 daemon 记录中计入引擎 daemon 的 token、请求数与缓存占比；仅当记录的缓存快照覆盖其所统计的输入时才显示缓存占比。
- **删除：** 删除引擎 Bot 会移除 daemon 记录；本地外部日志仍保留在磁盘上（界面暂不清理）。

### Gemini（插件厂商 Bot）

在网关主机安装 `zettcode[code-agents]` 后，可在 **新建机器人 → 后端** 中使用 **Gemini**。在网关环境中设置 `GEMINI_API_KEY` 或 `GOOGLE_API_KEY` 并重启网关。**默认** 使用 `gemini-3.5-flash-lite`。

- **纯文本：** Gemini 通过 Google Python SDK 运行，不需要工作区，也不具备文件、工具或 shell。重启后聊天记录仍可见，但模型上下文随停止清空。
- **群聊：** 它只响应你从所属网关发出的消息，不响应其他机器人的消息。停止 Bot 不会将其移出群组。
- **重启恢复：** 网关重启后会尝试恢复一次此前在线的厂商 Bot（重新校验策略与工作区）；手动停止的 Bot 保持停止。

`zettcode[code-agents]` 只提供 Gemini；Codex、Claude Code 与 AGY 已作为上述外部引擎 Bot 内置提供。

### 修复机器人登记文件 {#recover-the-role-registry}

网关在 `~/.zettcode/gateway`（或 `--directory`）下的 `roles.json` 中记录归属的机器人 ID：原生 daemon ID（含外部引擎 Bot）是普通条目，插件厂商 Bot 是启动配置对象。切勿手工填入来自 `daemon list` 或关系图的 ID。降级至旧版网关前，先备份 `roles.json` 并移除 Gemini 条目。

- **daemon 记录已缺失：** 经认证的 `DELETE /api/daemons/{id}` 会从 `roles.json` 移除归属 ID 而不删历史；若 daemon 记录仍存在，该接口执行常规删除（原生 daemon 可能因此永久删除对话；引擎 Bot 的本地外部日志仍保留在磁盘上）。
- **删除后登记更新失败：** 先停止网关（`zettcode gateway stop`），备份 `roles.json`，仅从 JSON 数组中删除报错提示的 ID（保持合法 JSON，空数组写 `[]`），再重启网关。切勿在网关运行时编辑该文件。
- **启动后登记失败：** 先停止报错的 daemon（必要时加 `zettcode daemon stop <id> --force`），用 `zettcode daemon kill <id>`（勿用 `daemon delete`）清除记录，修复 `roles.json` 后重启网关。

## 关系图与回放 {#the-graph}

![网关中的关系图，展示会话与群之间的实时消息](/demo/graph.gif)

- **图形元素：** 圆点代表会话；带 `#名称` 标签的轮廓圈出群成员；移动标记代表传输中的消息。
- **交互查看：** 悬停节点看标题、工作区和所属群；悬停连线看通信量；悬停移动标记看消息正文；按 `Tab` 轮换节点详情。点击 **Live messages** 中的条目可单条回放。
- **回放：** 切到 **Replay** 重播历史流量而不重新发送消息。默认跳过空闲时段，单窗口上限 20,000 条最新消息。点 **Back to live** 返回实时视图。

## 指标与审计日志

- **Prometheus 指标：** `GET /metrics` 返回 Prometheus 文本格式指标，便于接入仪表盘或告警；使用 `--read-token` 即可访问。
- **审计日志：** 每次登录、被拒请求和变更操作都会向网关目录的 `audit.jsonl` 追加一行 JSON（时间、token 类型、客户端地址、路由、状态码，绝不记录 token 或消息正文），达到 5 MB 自动轮转。

## 下一步

- [桌面端、手机端与编辑器客户端](/zh/guide/multi-agent/clients)：在 Electron、Android 中打开网关，或接入 Zed ACP。
- [会话消息与群聊](/zh/guide/multi-agent/messaging)：会话名称、群聊与 broker CLI。
- [后台 agent](/zh/guide/multi-agent/daemons)：在终端直接管理 daemon。
