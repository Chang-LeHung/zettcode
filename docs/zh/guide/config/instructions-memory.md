# 项目指令与记忆

使用 `AGENTS.md` 为项目提供受版本控制的明确规则；启用 `memory` 插件后，代理还可以在项目目录之外持久化保存个人与项目记忆，跨会话复用。

## 项目指令（`AGENTS.md`） {#project-instructions}

ZettCode 会自动发现并注入适用于当前工作区的 `AGENTS.md` 文件，无需手动粘贴到对话中。

### 发现与优先级 {#precedence}

发现过程从工作区目录开始，一路向上查找到文件系统根目录。按由外到内的顺序加载，越靠近工作区的文件优先级越高：

```text
~/AGENTS.md
~/projects/AGENTS.md
~/projects/api/AGENTS.md
~/projects/api/service/AGENTS.md    # 最后加载，冲突时以此为准
```

- 每次请求都会重新读取文件，修改后下一轮立即生效，无需重启。
- 只加载工作区本身及其祖先目录。在 `~/projects/api` 启动不会读取子目录中的 `AGENTS.md`；处理嵌套子包时请使用 `zettcode -w /path/to/subdir` 启动。

### 编写有效的规则 {#writing-rules}

像给新同事交接项目一样，写清可执行命令、目录边界与不变量：

```md
## 工具链
- Python 3.12+ 与 `uv`；Ruff 行宽 `line-length = 120`。
- 交付前运行 `make check`。

## 范围
- `src/app/` 存放核心服务；`tools/` 存放一次性脚本。
- 保持 `src/app/api.py` 的对外接口稳定。
```

具体命令（如“运行 `make check`”）远胜空泛要求（如“写好代码”）。明确列出禁止修改的文件与目录。注意 `AGENTS.md` 每次请求都会发送给模型接口，切勿写入密钥，且仍需亲自核对 diff 与测试输出。

### 限制与关闭 {#instructions-limits}

- **仅作指导，不具授权能力：** `AGENTS.md` 无法放宽 Shell 权限或覆盖 ZettCode 内置规则，克隆来的仓库不能借此扩大代理权限。
- **长度上限：** 超过 32,000 字符的文件会被截断并附加标记，而非整份丢弃；无法读取的文件会被静默跳过。
- **全局关闭：** 在 `~/.zettcode/config.toml` 中添加：

```toml
[agents_md]
enabled = false
```

## 工作区记忆 {#workspace-memory}

工作区记忆**默认关闭**。在 `~/.zettcode/config.toml` 中启用 `memory` 插件并重启：

```toml
[plugins]
enable = ["memory"]
```

启用后，ZettCode 在项目仓库之外维护两份持久记忆：

| 范围 | 目录 | 内容 |
| --- | --- | --- |
| 个人 | `~/.zettcode/memory/personal/` | 你的角色、工作偏好与通用纠正。所有工作区共享。 |
| 项目 | `~/.zettcode/memory/<repo>-<digest>/` | 仓库外决策、代码和 Git 未体现的上下文与项目反馈。同一仓库的多个 worktree 共享。 |

如果你用的是更早版本的 ZettCode，个人笔记仍在 `~/memory/personal/`。迁移一次即可：

```bash
mkdir -p ~/.zettcode/memory
mv ~/memory/personal ~/.zettcode/memory/personal
```

如果 `~/.zettcode/memory/personal` 已经存在（升级后 agent 已经往里面写过），`mv` 会把旧目录套进它里面。这时改为把文件复制过去，同名文件保留较新的那份，然后删除 `~/memory/personal`。

每个目录包含一份 `MEMORY.md` 索引以及索引指向的主题文件：

- `MEMORY.md` 索引在每次请求时加载（每行一条指针，不超过 150 字符，上限为 200 行或 25,000 字节；触发上限时会在请求中说明）。
- 当索引表明某主题相关时，代理使用常规文件工具按需读取对应主题文件。
- 记忆跨会话与重启持久保留。

### 记忆的写入与召回 {#memory-lifecycle}

当代理学到持久信息（用户纠正、确认的偏好、外部决策或常用参考）时，会写入或更新主题文件。系统要求代理：

- 修正或删除失效条目、合并重复项，并使用完整 ISO 日期（如 `2026-03-05`，不写“周四”）。
- 不记录代码、Git 历史或 `AGENTS.md` 已经说明的内容，也不记录当前临时任务或一次性调试步骤。

### 查看、清除与隐私 {#memory-management}

在有内容需要保存之前，记忆目录可能尚未创建。随时可在终端中查看索引：

```bash
cat ~/.zettcode/memory/*/MEMORY.md
```

- **清除记忆：** 直接删除对应目录（`~/.zettcode/memory/personal/` 或 `~/.zettcode/memory/<repo>-<digest>/`），下次会话即重新开始积累。
- **临时忽略：** 在对话中要求代理忽略记忆，它会将索引视为空。
- **隐私说明：** 记忆绝不会写入项目仓库或提交到 Git。但两份 `MEMORY.md` 索引每次请求都会发送给模型接口，切勿在其中存放密钥。
