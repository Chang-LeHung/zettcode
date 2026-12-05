# 快速开始

## 需要什么

- Python 3.10+，macOS、Linux 或 Windows 都可以（Windows 请用 Windows Terminal）。
- 一个 OpenAI 兼容接口，或 Anthropic 的 Messages API，以及对应的 token。

## 安装

::: code-group

```bash [uv]
uv tool install "zettcode[all]"
```

```bash [pip]
pip install "zettcode[all]"
```

:::

引号要保留：`fish` 和 `zsh` 会把没加引号的 `[all]` 当作通配符。单独的 `zettcode` 是终端、网页网关、服务器和
SDK；`[all]` 另外安装五个[插件](/zh/guide/plugins)，包括 `/monitor`、`/recap`、各厂商模型和远端工作区面板 `/ssh`。
它也会为嵌入使用者安装 `code-agents`，但网页网关不会启动或恢复 [Codex 和 Claude Code 会话](/zh/guide/code-agents)。

## 连接模型 {#先配一个模型}

运行 `zettcode`，在窗口里加一个模型：

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

这会把一条 `[[models]]` 写进 `~/.zettcode/config.toml`，并把它设为当前模型。模型 id 和 API 根地址用你供应商的，
token 是密钥。

也可以在 ZettCode 里输入 `/config`，打开添加模型的表单，填写相同的字段：

![添加模型的表单，包含模型 ID、显示名称、URL 和 API 密钥](/screens/config-form.svg)

如果更习惯编辑文件，也可以把同一条配置写进 `~/.zettcode/config.toml`：

```toml
[[models]]
model = "deepseek-v4-pro"
display_model = "DeepSeek Pro"
token = "sk-..."
base_url = "https://api.deepseek.com"
context_window = 1000000
```

所有键、多模型配置和环境变量见[配置参考](/zh/guide/config#models)。

## 发出任务

在你要工作的目录里启动：

```bash
cd ~/projects/api
zettcode
```

输入任务，按 **Enter**：

> 给 GET /users 加上 limit/offset 分页，并补上测试

说清楚范围和怎么验证，比“优化一下项目”好审阅。第一次看一个陌生仓库，可以先只读：

> 说明这个项目的入口在哪里，以及如何运行测试。先不要修改文件。

模型要执行 shell 命令时，面板会先问你：`y` 执行一次，`p` 记住这条，`s` 不再问只读命令，`a` 不再问，`Esc` 拒绝。
文件编辑不会问，所以接受改动前先看 diff。

输入框为空时按 **Ctrl-D** 退出，终端会打印恢复当前会话的命令。

## 在 Zed 中使用 ZettCode（ACP 预览）

配好模型后，在 Zed 的设置里添加一个[自定义 agent](https://zed.dev/docs/ai/external-agents)：

```json
{
  "agent_servers": {
    "ZettCode": {
      "type": "custom",
      "command": "zettcode",
      "args": ["acp"]
    }
  }
}
```

如果 Zed 找不到 `zettcode`，把 `command` 换成它的绝对路径。打开本地项目，在 Agent Panel 中选 **ZettCode**。
需要确认的 shell 命令会在编辑器里弹出审批。工具读写的是磁盘上的文件，交给 ZettCode 处理之前先保存未保存的内容。

预览版接受文本和资源链接。每条连接只绑定一个工作区，同一时间只能运行一轮对话。资源链接作为引用传给模型，不会自动读取。
会话保存在 ZettCode 本地，但 Zed 不能重新打开前一次连接的会话。编辑器为新会话传来 MCP 服务器、额外工作区目录、
系统提示或配置项时，预览版会拒绝请求、不创建会话；请从编辑器里该 agent 的配置中移除它们，ZettCode 自己的 MCP 配置仍然生效。
SSH 项目不在本次预览范围内。

## 下一步

- [它能做什么](/zh/guide/capabilities)：JIT harness、`/code-review`、后台 agent、群和网关。
- [界面](/zh/guide/interface)：屏幕上每一行是什么意思。
- [命令](/zh/guide/commands)：所有斜杠命令，以及 `zettcode` 命令行。
