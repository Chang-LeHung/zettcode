# Skills 与 MCP

不写 Python 也能用两种方式扩展 ZettCode：**skill** 提供可复用的指令，**MCP 服务器**提供外部工具。两者默认启用，添加对应文件后才会加载。

## Skills

一个 skill 是一个包含 `SKILL.md` 的目录，YAML front matter 写 `name` 和 `description`，正文写指令：

```md
---
name: code-review
description: Review a diff with the team checklist
---

把 diff 读两遍。先看错误处理，再看命名，最后看测试。
发现的问题按严重程度从高到低列出来。
```

初始阶段只有 `name` 和 `description` 进入提示词。只有当任务匹配时，模型才加载正文，从而避免大量 skill 占满上下文窗口。

### 使用 skill

在输入框中用 `@` 显式引用一个 skill：

> 用 @code-review 帮我审一下刚才的改动

历史记录只保存 `@code-review` 本身，不会把整段指令展开进去。不加 `@` 时，模型会看到所有 skill 的名称和描述，并在需要时自动加载正文。

将项目级 skill 放在 `<工作区>/.zettcode/skills/<名称>/SKILL.md` 即可，无需额外配置。skill 只提供指令，它可以引导模型使用现有工具，但不会新增工具。

如果 `@` 菜单里找不到你的 skill，检查目录路径、front matter 中的 `name` 字段，以及 `[skills] enabled` 是否为 `false`。

## 发现位置与作用域 {#where-they-live}

| 位置 | 内容 |
| --- | --- |
| `[skills] roots` | 额外目录，优先搜索（`roots = ["~/team-skills"]`） |
| `<工作区>/.zettcode/skills/`、`<工作区>/.agents/skills/` | 项目 skill，随仓库提交 |
| `~/.zettcode/skills/`、`~/.agents/skills/` | 个人 skill，在所有项目中生效 |
| `~/.zettcode/`、`~/.agents/`、`<工作区>/.zettcode/`、`<工作区>/.agents/` 下的 `mcp.json` | MCP 服务器定义 |

同名定义以靠前的位置为准，因此项目内的定义会覆盖个人定义。通过 `scope` 控制读取哪一侧：

| `scope` | skills | MCP 服务器 |
| --- | --- | --- |
| `"both"`（默认） | 先项目，后个人 | 合并；同名以项目为准 |
| `"workspace"` | 仅项目 | 仅 `<工作区>/.zettcode/mcp.json` |
| `"global"` | 仅个人 | `~/.zettcode/mcp.json`，以及 `~/.agents/mcp.json`（除非 `[mcp] config` 指定了文件） |

```toml
[skills]
scope = "global"      # 忽略项目自带的 skills

[mcp]
scope = "global"      # 绝不启动项目自带的 MCP 服务器
```

::: warning 仓库里的文件默认会被读取
skill 是模型会遵循的指令，MCP 条目是 ZettCode 会执行的命令。打开包含 `.zettcode/mcp.json` 的仓库会启动其中定义的服务器。信任仓库前先检查这些文件；对不信任的仓库，将 `scope` 设为 `"global"`。
:::

## MCP 服务器

ZettCode 从 `~/.zettcode/mcp.json`（或 `[mcp] config` 指定的文件）读取服务器定义，并将每个工具注册为 `<服务器>__<工具>`，与内置工具并列。

### 本地服务器（stdio）

```json
{
  "servers": {
    "browser": {
      "command": "npx",
      "args": ["-y", "chrome-devtools-mcp@latest"]
    }
  }
}
```

### 远程服务器（Streamable HTTP）

```json
{
  "servers": {
    "docs": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:9000/mcp"
    }
  }
}
```

| 键 | 含义 |
| --- | --- |
| `command` | 本地服务器的可执行程序，必须在 `PATH` 上。 |
| `args`、`env`、`cwd` | 本地服务器的参数、环境变量和工作目录。 |
| `url`、`headers` | 远程服务器的地址与请求头（配合 `"type": "streamable-http"`）。 |

`mcpServers` 可作为 `servers` 的别名。MCP 服务器是外部程序，不随 ZettCode 打包，首次启动可能会下载依赖包。设置 `[mcp] enabled = false` 可完全关闭 MCP。

::: warning MCP 服务器不受 shell 审批保护
MCP 服务器以独立进程运行，其工具不会经过 shell 审批提示。不要把密钥提交到版本控制：在 `env` 或 `headers` 中使用 `${env:VAR}` 从进程环境变量读取（字面量用 `$${env:VAR}` 转义），并尽量固定版本号而非使用 `@latest`。
:::

## 验证工具

修改 `mcp.json` 后重启 ZettCode，然后按功能让模型调用新工具，例如：

> 用浏览器工具打开 `http://localhost:3000`，检查是否有控制台错误。

## 排错

| 现象 | 行为 |
| --- | --- |
| 服务器未启动或启动过慢 | 本次请求跳过该服务器，对话中提示一行并告知模型其工具不可用。 |
| 工具报错或服务器中途崩溃 | 作为失败的工具结果返回服务器的错误信息；无响应的调用在五分钟后超时。 |
| `mcp.json` 中某一条格式错误 | 忽略并点名该条目，其余服务器照常加载。 |
| `mcp.json` 不是合法 JSON | 本次运行关闭 MCP 并说明原因。修复文件后重启。 |

ZettCode 占用终端时，stdio 服务器的输出横幅会写入 `~/.zettcode/log/tui.log`；本地服务器无响应时先查看该日志。

## 下一步

- [插件](/zh/guide/extend/plugins)：安装和配置 Python 插件。
- [配置参考](/zh/guide/config/reference)：查看全部 `[skills]` 与 `[mcp]` 配置键。
- [权限与审批](/zh/guide/terminal/approvals)：了解 shell 权限与外部工具的边界。
