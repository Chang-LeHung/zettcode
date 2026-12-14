# 代码评审

`/code-review` 将工作区未提交改动的审查任务委派给后台评审智能体，同时让你继续留在主对话中。如果当前改动已有在线评审者，后续轮次会自动复用它以保留前几轮的评审上下文。

```text
/code-review
/code-review src/api.py 里的错误处理
```

命令后的文本指定审查重点；留空时默认排查缺陷、回归与可维护性问题。对话区只显示你输入的命令，不展开内部发给评审者的任务书。

## 评审循环 {#what-happens}

1. 主智能体通过 `git status --short`、`git diff HEAD` 及相关未跟踪文件收集改动。
2. 查找 `parent_session_id` 与当前 `ZETTCODE_SESSION_ID` 匹配的在线评审者；若不存在，则以简短 `--name`（如 `review-parser`）和 `--parent-session-id self` 启动后台 daemon，并在后续轮次沿用该名称。
3. 通过 `send_message` 发送改动与关注点后结束当前轮次，不主动轮询。评审者在新轮次中返回具体的 `file:line` 问题列表或 `clean`。
4. 主智能体修复问题并将最新状态发回同一评审者复查，直至评审者回复 `clean`。

## 评审者权限

评审者按指令保持只读（不编辑、不写文件、不提交）。这是提示词约束，并非沙箱隔离。

由于后台 daemon 无法交互式询问用户，其 shell 权限按当前 `/permission` 级别映射：

| 你的级别 | 评审者级别 |
| --- | --- |
| `full` | `full` |
| `safe` | `safe` |
| `ask` | `safe`（后台无交互用户可询问） |
| `deny` | 不启动；主智能体自行读取相关文件并列出清单 |

启动关联评审者需要访问本地会话 broker。若 `safe` 沙箱阻断了通往 broker 的网络访问，主智能体会改为自行完成评审。

## 管理与排障

以下场景不适合使用 `/code-review`：

- 工作区不是 Git 仓库，或没有未提交的改动。
- 需要评审已提交的分支或特定 commit，而非工作树改动。
- 不希望第二个会话消耗额外 token。

任务交接不代表评审结束。若长时间未收到回复：

1. 运行 `/hub`，按 `Tab` 切换到 **Daemons**，按交接消息中的名称找到对应评审者。
2. 在 shell 中查看日志：

```bash
zettcode daemon log <id>
```

3. 评审完成后停止评审者（保留记录与已保存对话）：

```bash
zettcode daemon stop <id>
```

完整 daemon 管理命令见[后台智能体](/zh/guide/multi-agent/daemons)。
