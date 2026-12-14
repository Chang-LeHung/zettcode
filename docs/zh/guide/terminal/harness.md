# JIT Harness

启用 JIT harness（默认开启）后，模型可为当前任务编写专用 Python 工具放入会话专属仓库，通过 `repo_load` 加载并在同一轮次调用——将重复的多步操作封装为单次工具调用。

![`/harness` 页面：每个会话一个仓库——loader-tools、pager-tools、parser-tools——标出当前会话，旁设 Tools 与 Files 标签页](/screens/harness.svg)

## 工作原理

1. 模型将工具写入按工作区隔离的目录：`~/.zettcode/harness/<项目名>-<哈希>/<会话 id>/`。哈希取自项目完整路径，同名 `app` 仓库互不干扰，且兼容 Windows 保留名（如 `CON`）。
2. 调用 `repo_load` 在子进程中导入该包，避免崩溃或卡死拖垮主会话。
3. 像调用内置工具一样调用已加载的工具。

每个会话复用同一个仓库。harness 目录位于 `~/.zettcode/sessions/` 之外，清理会话不会删除 harness。其他工作区的工具不会被自动加载，除非你主动借用。

## 开关与生成工具

| 方式 | 效果 |
| --- | --- |
| `config.toml` 中 `[harness] jit = false` | 启动时默认关闭 harness。 |
| `/plugins` | 为下次启动切换开关。 |
| `/harness gen [描述]` | 为本次运行开启 harness，并要求模型为当前工作区构建工具。 |
| `/harness reset` | 为本次运行关闭 harness，不删除任何文件。 |

```text
/harness gen 列出这个仓库里的 TODO 注释，按文件分组
```

`/harness gen` 将你的描述原样作为需求交给模型，并要求模型仅在 harness 目录内写入（提示词约束，非沙箱）。请求运行期间拒绝执行该命令。

## 浏览与借用 harness {#the-page}

`/harness` 打开只读面板，列出本机所有非空 harness 仓库：

- 按 `Tab` 在 **Harnesses**、**Tools** 和 **Files** 之间切换。
- 在其他会话的 harness 上按 `Enter` 将其**借用**到当前对话（标为 `in use`）；在自己会话的行上按 `Enter` 归还。
- 回复运行期间可浏览面板，但借用与归还需等待空闲。

借用期间，`/harness gen` 会写入所借用的目录。借用关系通过 `~/.zettcode/harness/.borrowed/` 下的标记文件随会话持久保存（删除即可取消记录），`/resume` 后继续生效。`/harness reset` 仅关闭 harness，不结束借用。切换或关闭已启用的 harness 会改变工具列表，可能导致下一轮次无法命中 prompt cache。

## 执行与沙箱

| Shell 级别 | Harness 代码运行环境 |
| --- | --- |
| `full` | 以当前账号完整权限运行。 |
| `safe`、`ask` | 在 [`safe` 沙箱](/zh/guide/terminal/approvals#the-safe-sandbox)内运行。 |
| `deny` | 在 `safe` 沙箱内运行（harness 工具不属于 shell 命令）。 |

沙箱隔离仅在系统具备可用沙箱（macOS 的 `sandbox-exec`、Linux 的 `bwrap`）时生效。无沙箱环境下，即使处于 `deny` 级别，生成工具仍以你的账号权限运行（ZettCode 每会话警告一次）。如需阻止执行，请关闭 harness，不要依赖 `/permission`。

## 编写自定义 harness

harness 仓库根目录需包含 `__init__.py` 和 `MANIFEST`。`profile_tools` 从会话历史统计各工具的调用次数、成功率、耗时、输入输出大小及近期错误（`calls=0` 默认统计上次压缩至今，`calls>0` 统计最近 N 次，`calls=-1` 扫描完整历史）。

手动编写 harness 的步骤：

1. 在使用独立 harness 的会话中，让 ZettCode 调用 `repo_create`（名称填 `project_tools`）并记下返回路径。
2. 编辑该目录中的 `MANIFEST`：

```toml
name = "project_tools"
version = "0.1.0"
description = "这个项目的辅助工具。"
tools = ["project_checklist"]
```

3. 保留 `__init__.py`，新增 `checks.py`：

```python
from zett_agent.tools.base import tool


@tool
def project_checklist() -> list[str]:
    """返回交付改动前应完成的检查。

    Guidelines:
        - 在报告项目改动完成前使用。
    """
    return ["检查 diff", "运行相关测试", "说明哪些检查没有运行"]
```

4. 让 ZettCode 调用 `repo_load`，确认 `project_checklist` 出现在列表中并试调一次。每次修改后重新调用 `repo_load`。

### 使用 `BAN_TOOLS` 禁用工具

在 `MANIFEST` 同级目录创建 `BAN_TOOLS`，每行写一个完整工具名：

```text
bash
browser__click
```

ZettCode 在每轮开始时读取 `BAN_TOOLS`，并将匹配的工具（内置工具、MCP 工具 `<服务器>__<工具>` 及 JIT 管理工具）从模型可用列表中移除。这属于工具过滤而非沙箱，不影响历史消息。若文件无法读取或无效，ZettCode 会发出警告并沿用内存中最近一份有效名单（或无禁用规则）。

加载器会拒绝声明或定义了被禁用工具名的仓库。若要替换内置工具，先将其禁用，再为替代工具取一个**不同**名称（内置与管理工具名保持保留）。

### 设为默认 harness

将验证通过的 harness 保存到库并设为默认 harness 仓库（不影响内置工具集）：

```text
/harness save project-tools
/harness use project-tools
```

执行 `/harness use --none` 可切回每会话独立 harness。

## Harness 库

Harness 库按名称全局存储仓库，跨所有工作区共享。

**命令行（`zettcode harness`）**——管理库仓库，不启动会话：

```bash
zettcode harness add acme/todos                 # 从 GitHub 拉取、预览并确认安装
zettcode harness add acme/todos@v2 --as todos-v2
zettcode harness list                           # 列出名称、版本、工具、来源、commit 与状态
zettcode harness show todos
zettcode harness update todos                   # 拉取上游、预览差异并确认更新
zettcode harness fork todos my-todos            # 创建无上游的本地副本以便修改
zettcode harness remove my-todos
```

**会话内（`/harness`）**——将库中的 harness 绑定到会话：

```text
/harness use todos          # 所有会话使用该库 harness，直至切换
/harness use --none         # 恢复每会话独立 harness
/harness save notes         # 将当前会话的 harness 保存进库
/harness fork todos mine    # 复制库 harness 以便本地修改
```

- `add` 依赖 `git`，支持 `owner/repo`、`owner/repo@ref` 或 `https://github.com/owner/repo`。仓库根目录必须有 `__init__.py` 和 `MANIFEST`。校验时不导入任何代码；安装会固定到预览的 commit 且不自动更新。
- 若存在本地修改（`changed`）、安装残缺（`repository missing`）或 `SOURCE.json` 被改动（`record damaged`），`update` 会拒绝覆盖，需先 `fork` 或加 `--force`。已运行的会话保持已加载模块，更新在下次会话生效。
- `remove` 拒绝删除正在使用的 harness，需先运行 `/harness use --none`。
- 当前已在使用库 harness 时不能执行 `save`，请改用 `fork`。

## 限制

- 在 `/permission full` 下无沙箱隔离，harness 代码拥有你的完整账号权限。
- `/harness reset` 仅阻止后续轮次加载工具，不会删除文件。
- 会话被其他 ZettCode 进程锁定时，`/harness gen` 不会生效。

配置项见[配置参考](/zh/guide/config/reference)中的 `harness.jit`，命令限制见[命令参考](/zh/guide/terminal/commands)。
