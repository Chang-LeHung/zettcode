# 会话管理

每段 ZettCode 对话都以只追加事件树的形式实时落盘。正常退出不会删除历史记录。

## 恢复会话

退出 ZettCode 时，终端会打印可直接复制粘贴的恢复命令：

```text
resume this session: zettcode resume 01a10b75 --workspace ~/projects/api
```

| 场景 | 命令 |
| --- | --- |
| ZettCode 内打开选择器 | `/resume` |
| ZettCode 内按 id 直接恢复 | `/resume 01a10b75` |
| 从 shell 启动恢复 | `zettcode -r 01a10b75 -w ~/projects/api` |

不带参数直接运行 `zettcode` 总是开启新会话。会话按工作区路径隔离，同一仓库的两份独立检出各自维护会话列表。

![`/resume` 面板：搜索框下方列出五个会话，每行显示更新时间、条目数、输入/输出 token、缓存命中率与短 id](/screens/sessions.svg)

`/resume` 面板按最近更新时间倒序排列，并展示 token 总量与 `Cached` 缓存比例（无统计数据时显示破折号而非零）。直接打字可按标题或 id 过滤，按 `Enter` 打开高亮项，按一次 `Esc` 清空过滤词，再按一次关闭面板。

恢复会话会自动还原上次使用的模型和推理强度。保存的模型或档位不可用时的回退规则见[模型配置](/zh/guide/config/models)。

- `/new` 开启新会话，旧会话保留在磁盘上。
- `/clear` 仅清空可见对话区，会话本身及上下文记忆继续保持。

## 会话命名

首次回复后，ZettCode 会自动生成一个简短标题。使用 `/title <名称>` 可手动命名（自动命名不会覆盖手动标题）；不带参数运行 `/title` 则报告当前标题。未命名会话显示为 `New session`。

在 Bot 对话中，你也可以直接让 Bot 为当前对话命名或改名（例如“把这段对话命名为‘支付重试排查’”）。Bot 会调用 `bot_set_title` 修改自身对话标题，并享有与 `/title` 相同的手动标题优先级（不会被后台自动命名覆盖）；对话标题与 Bot Tasks 面板中的工作树任务标题相互独立。

## 分叉与回退

- **`/fork`**：将当前有效上下文（最新压缩摘要及其后消息）复制到新会话并切换过去，原会话完全不受影响。分叉会话继承原标题并附加 `(fork)`，对话区会打印两个会话的 id 与恢复命令。
- **`/rewind`**：在**同一**会话 id 内回退到任意历史用户提问并将其文本放回输入框修改，同时在磁盘上保留所有旧分支与已压缩历史。详见[回退对话](/zh/guide/terminal/commands#rewind)。

## 导出为 HTML {#exporting}

将完整会话（所有轮次、工具调用、耗时、压缩摘要及当前上下文）导出为内联样式和脚本的单文件 HTML：

```text
/export report.html
```

不传路径时默认输出到 `<工作区>/zettcode-<会话 id>.html`；相对路径相对于工作区解析。

导出页面左侧为轮次导航栏，右侧展示选中轮次的事件明细，最后一项为当前上下文。`/btw` 旁路提问不包含在内。HTML 导出仅为只读快照，无法重新导入；如需备份可恢复的会话，请复制 `~/.zettcode/sessions/` 下对应的工作区目录。

::: warning
导出文件可能包含源码、提示词、文件路径及敏感工具输出。分享前请先检查内容。
:::

## 会话锁

同一会话同一时刻只能由一个 ZettCode 进程写入。打开会话时会获取 `session.lock` 的操作系统文件锁，进程退出时自动释放，不会残留需要手动清理的过期锁。

若恢复的会话正被另一进程打开，终端会进入**只读模式**，输入框替换为挂锁图标：

- 斜杠命令仍可用，但所有写入操作（发送消息、`/btw`、`/title`、`/compact`）均被拒绝，且该会话不会出现在 [`@` 消息](/zh/guide/multi-agent/messaging)列表中。
- 使用 `/new` 开启新会话，或使用 `/fork` 分叉出可写副本。
- ZettCode 每隔几秒自动重试获取锁并在释放后重新加载；在挂锁上按 `Enter` 可立即重试。

## 存储布局

所有会话保存在 `~/.zettcode/sessions/` 下，按工作区键分组：

| 路径 | 内容 |
| --- | --- |
| `<工作区键>/` | 解析后的工作区绝对路径，`/` 替换为 `-`（如 `-Users-me-projects-api`）。 |
| `<id>/data.jsonl` | 只追加对话树。每条记录指向父节点；压缩仅追加摘要记录，不删除原始历史。 |
| `<id>/metadata.json` | 标题、时间戳和模型信息。仅在启动、改名或切换模型时写入，列举会话无需解析 `data.jsonl`。 |
| `<id>/session.lock` | 活动进程持有的系统文件锁。 |
| `<id>/tool-output/` | 过长的 shell 命令、MCP 工具、子智能体及插件输出。 |

从未收到过消息的空会话在退出时自动删除（终端异常关闭残留的空目录会在下次启动时清理），但已用 `/title` 命名的会话会保留。

超长工具输出仅向模型展示首尾节选并附带 `tool-output/` 中的完整文件路径。输出保存在会话目录而非项目目录中，不会污染 `git status` 或代码搜索；旧版本遗留的 `.zett-tool-output` 目录可安全删除。

### 外部引擎会话 {#external-harness-sessions}

Claude Code、Codex 与 AGY 的前台与 daemon 会话将本地记录保存在另一套日志中：`~/.zettcode/daemon/external-history/<工作区键>/<会话 id>/`（`events.jsonl` 与 `events.jsonl.meta.json`；设置 `$ZETTCODE_DAEMON_DIR` 时会替换 `~/.zettcode/daemon`）。`/resume` 只列出前台日志；`/hub` 与网页网关浏览 daemon 日志。删除网关引擎 Bot 会移除其 daemon 记录，但该日志仍保留在磁盘上。
