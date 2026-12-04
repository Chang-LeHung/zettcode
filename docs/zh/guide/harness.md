# JIT harness

开启 harness 后，模型可以为眼前的任务写它需要的工具（一个或几个，放在同一个 repository 里），用 `repo_load`
加载，并在同一轮里调用；重复出现的步骤就能交给工具，而不是一遍遍重读重敲。它默认开启。

![`/harness` 页面：每个会话一个 repository——loader-tools、pager-tools、parser-tools——当前会话被标出，旁边是 Tools 和 Files 两个标签页](/screens/harness.svg)

## 每个工作目录一份 harness

harness 属于它服务的那个项目。某个会话的目录是
`~/.zettcode/harness/<项目名>-<哈希>/<会话 id>/`，哈希取自项目完整路径：两个都叫 `app` 的 checkout 会得到
不同的目录，Windows 不接受的名字（`CON`）也能有一份。在这里工作的会话不会加载该项目目录之外的任何东西，
所以为一个仓库写的工具不会出现在另一个仓库里；而这个目录放在会话存储**旁边**而不是里面，清空会话不会删掉它。

借用是唯一的例外，而且是你主动要的：见下面的[页面](#the-page)。

## 会发生什么

1. 模型把工具写进 `~/.zettcode/harness/<项目名>-<哈希>/<会话 id>/`。
2. 它用 `repo_load` 加载工具。代码在子进程里导入，所以崩溃或卡死不会影响你的会话。
3. 它像其他工具一样调用它。每一步都是可以展开的行。

一个会话保留一个仓库，之后复用它。

## 打开或关闭

| 方式 | 效果 |
| --- | --- |
| `[harness] jit = false` | 每次运行都以关闭状态启动。 |
| `/plugins` | 为下次启动切换开关。 |
| `/harness gen [描述]` | 为本次运行打开它，让模型为这个工作区造工具。 |
| `/harness reset` | 为本次运行关掉它，不会删除任何东西。 |

```toml
# ~/.zettcode/config.toml
[harness]
jit = false
```

```text
/harness gen 列出这个仓库里的 TODO 注释，按文件分组
```

`gen` 把你的描述作为要求交给模型，同时告诉它把写入限制在 harness 目录、不要改你的项目——这是指示，不是沙箱。
请求进行中不接受这条命令。

## 页面

`/harness` 打开机器上所有 harness 的只读表格，就是本页顶部那张图：每个 repository 一行，写着造它的是哪个会话、
它是做什么的。`Tab` 在 harness、工具和文件之间切换，所以这页也回答了「它到底能做到什么」和「它记下了什么」。
在别的会话那行按 `Enter` 会把它借给当前对话——这是项目之外的工具有办法进来的唯一一条路；页面会在那一行的说明后面标上
「in use」。在你自己的那行按 `Enter` 就还回去。回复期间可以浏览页面；忙碌时按 `Enter` 不会借用或归还，页面也不会关闭。
等当前操作结束后，再按一次 `Enter` 才会生效。`/harness reset` 只是关掉 harness，借用不会结束；在借用期间，
`/harness gen` 会造在借来的文件夹里，而不是你自己的。借用或归还之后，对话里会写明是哪个 harness。借用会跟着这个对话保存：之后 resume 它（本窗口或以后的窗口），仍然在借来的 harness 里工作（除非那个文件夹已被删）。记录是 `~/.zettcode/harness/.borrowed/` 下的一个小文件，删掉它就忘掉这次借用。harness 开着时，这会改变
请求里的工具，所以下一次请求可能不会命中 prompt cache（见[模型](/zh/guide/models#读懂状态行)）；关着时没有挂载任何工具，
也就没有损失。`/harness reset` 关掉 harness 同样会把工具从下一次请求里拿掉，也可能不命中 cache。选中标着「in use」的
那行不会有任何变化，也不会有提示。

只有已经有 repository 的 harness 才会列出来：空的目录还不算一个 harness。

## 代码在哪里运行

| shell 级别 | harness 代码 |
| --- | --- |
| `full` | 拥有你自己的权限。 |
| `safe`、`ask` | 在 `safe` 沙箱里。 |
| `deny` | 仍然运行，在 `safe` 沙箱里：它不是 shell 命令。 |

表里的沙箱限制只在机器有可用沙箱时生效。没有沙箱时，即使 shell 档位是 `deny`，生成的工具仍会以你的权限运行；ZettCode 会在每个会话里警告一次。要阻止这些工具运行，请关闭 harness，不要只依赖 shell 档位。

## 仓库

harness 仓库要在 `__init__.py` 旁边放一个 `MANIFEST`：名字、版本、描述，以及它声明的工具。`BAN_TOOLS` 文件
禁用当前 harness 中的同名工具，同时禁止仓库定义它们。`profile_tools` 报告每个工具用得怎么样——调用次数、成功率、耗时、输入输出
大小、最近的错误——从保存的对话里读取，所以重启后还在。它的 `calls` 参数决定统计多少：`0`（默认）表示上次压缩
之后的当前上下文，正数表示最近这么多次工具调用，`-1` 表示整段保存的对话，包含已经压缩掉的历史。

### 自己编写并切换 harness

工具不一定非要让模型来写。先开一个使用自己独立 harness 的新会话，让 ZettCode 调用 `repo_create`，仓库名填 `project_tools`。它会创建 Python 包并返回目录路径。用编辑器打开这个目录，把 `MANIFEST` 写成下面这样：

```toml
name = "project_tools"
version = "0.1.0"
description = "这个项目的辅助工具。"
tools = ["project_checklist"]
```

保留 `__init__.py`，在同一目录添加 `checks.py`：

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

让 ZettCode 调用 `repo_load`，确认返回的列表中有 `project_checklist`，再让它调用一次这个工具。改了 Python 文件或 `MANIFEST` 后，再调用 `repo_load`。也可以输入 `/harness` 查看仓库和文件。

**用 `BAN_TOOLS` 禁用工具。** 把文件放在 `MANIFEST` 同一目录，每行写一个完整的工具名。例如：

```text
bash
browser__click
```

ZettCode 在每轮开始时读取名单。这个 harness 启用时，名单里的工具不会出现在发给模型的工具列表中，也不能被调用。内置工具、MCP 工具（写完整的 `<服务器>__<工具>` 名称）和 JIT 管理工具都适用。它只影响之后的调用，不会删除会话历史里的工具记录。删掉对应行后，之后的请求可以按原有权限使用该工具。如果名单无法读取或格式无效，ZettCode 会在该轮提示，并沿用内存中为该会话和仓库保留的最近一份有效名单；没有保留有效名单则不应用禁用规则。这是工具过滤，不是沙箱。

仓库如果仍声明或定义被禁止的名字，加载器还是会拒绝加载。要淘汰生成的工具，可以移除实现和 `MANIFEST` 声明，再将旧名字加入 `BAN_TOOLS` 并重新加载。要用自定义工具代替内置工具，可以禁掉旧工具，但新实现要**另取名字**：内置和管理工具名仍然保留。

**换掉默认的 harness 仓库。** 确认工具能用后，把仓库保存到库里，并设为使用这份配置的会话的默认 harness。在 ZettCode 里依次输入：

```text
/harness save project-tools
/harness use project-tools
```

之后 `repo_load` 会从这个库 harness 加载，而不是从会话自己的仓库加载。想切回去则运行 `/harness use --none`。这里替换的是 **harness 仓库**，不是 ZettCode 的内置工具集。

## 库

harness 不一定是模型在本次会话里写的。库按名字保存 harness，不属于任何会话，所有工作区的所有会话都能用。有两个命令
在管它，它们是两回事：

**在终端里**，`zettcode harness` 负责获取和保存仓库。它运行完就退出，不会启动会话。

```text
zettcode harness add acme/todos            # 从 GitHub 下载，展示内容，你确认后才保存
zettcode harness add acme/todos@v2 --as todos-v2
zettcode harness list                      # 名字、版本、工具、来源、commit、状态
zettcode harness show todos
zettcode harness update todos              # 重新拉取来源，展示改动，确认后替换
zettcode harness fork todos my-todos       # 复制一份自己的，没有上游，可以随便改
zettcode harness remove my-todos
```

**在 ZettCode 里面**（终端窗口和编辑器），`/harness` 作用在你当前的会话上：

```text
/harness use todos          # 当前窗口里所有会话都在这个库 harness 里工作，之后每次启动也是
/harness use --none         # 各个会话重新用自己的 harness
/harness save notes         # 把当前会话的 harness 以某个名字保存进库
/harness fork todos mine    # 复制一份库里的 harness，自己改自己的
```

`add` 需要 `git`（没有的话请先安装），接受 `owner/repo`、`owner/repo@分支-标签-或-commit`，或
`https://github.com/owner/repo` 地址。仓库必须符合[上面的格式](#仓库)：根目录有 `__init__.py` 和 `MANIFEST`。这是你
主动要的仓库，所以不做其他限制，检查时也不会 import 任何东西。保存之前会展示它的 manifest、工具和文件，并固定在你
看到的那个 commit：它不会自己更新，`update` 会先展示改了什么。它的代码在会话加载时运行在你的机器上，沙箱就是
权限等级给 harness 的那个（`full` 下没有），所以保存之前请先读一读。

用 `use` 之后，所有会话都在这个 harness 里工作，模型写的东西会进到里面，下一个会话也能找到。`/harness` 页面会把它
标上 `in use`，你自己会话那一行写着 `using library/<名字>`；在你自己的那行按 `Enter`，会放掉你借来的 harness，回到
这一个。`update` 不会覆盖安装之后做过的修改（状态列会显示 `changed`；安装被中途打断或 `SOURCE.json` 被改过时，显示 `repository missing` 或 `record damaged`，`update` 对这三种都会拒绝，除非先 `fork` 或加 `--force`，被打断的更新还会说明旧目录在哪），想保留这些修改就用 `fork` 复制一份。已经在
运行的会话保留着它已加载的模块，更新要到下一个会话才看得到。正在 `in use` 的 harness 不能 `remove`，先
`/harness use --none`。如果当前会话本来就在某个库 harness 里工作，`save` 没有意义（它已经在库里了），请改用 `fork`。

## 限制

- 在 `full` 下它不是沙箱：代码拥有你的权限。
- `/harness reset` 只是让之后的请求不再使用这些工具，不删除文件。
- 会话被另一个 ZettCode 进程持有时，那边的 `gen` 什么也不改。

设置：[`harness.jit`](/zh/guide/config#可选参数参考)。命令：[命令参考](/zh/guide/commands)。
