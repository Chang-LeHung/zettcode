<p align="center">
  <img src="clients/vscode/media/logo.svg" width="120" alt="ZettCode 吉祥物" />
</p>
<h1 align="center">ZettCode</h1>
<p align="center"><strong>更快完成任务，消耗更少 token。</strong></p>
<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong><br />
  <a href="https://chang-lehung.github.io/zettcode/zh/guide/getting-started">快速开始</a> ·
  <a href="https://chang-lehung.github.io/zettcode/zh/">使用文档</a> ·
  <a href="https://marketplace.visualstudio.com/items?itemName=zettcode.zettcode">VS Code</a> ·
  <a href="https://github.com/Chang-LeHung/zettcode/releases">发布版本</a>
</p>

ZettCode 是一个能自己编写和复用工具的终端编码智能体。**JIT harness** 把重复步骤合成一次工具调用，只把模型需要的结果带回对话，不把中间输出都塞进上下文。使用 `full` 权限时，生成的工具以你的权限运行，不受沙箱限制。

<p align="center">
  <img src="docs/public/terminal.svg" width="1000" alt="ZettCode 读取文件、修改代码并运行测试的会话" />
</p>
<p align="center"><sub>示例对话由 ZettCode 的终端组件渲染。</sub></p>

## 快速开始

需要 **Python 3.10+**，以及 **OpenAI 兼容接口**或 **Anthropic Messages API** 的 token。

```bash
uv tool install "zettcode[all]"  # 或 pip install "zettcode[all]"
cd ~/projects/api
zettcode
```

用 `/config` 连接模型。以 DeepSeek 为例：

```text
/config add --model deepseek-v4-pro --token sk-... --url https://api.deepseek.com --context 1m --name "DeepSeek Pro"
```

输入任务，按 **Enter**。默认情况下，执行 shell 命令前会询问；用 `/resume` 继续之前的会话。安装步骤见[快速开始](https://chang-lehung.github.io/zettcode/zh/guide/getting-started)，`config.toml` 和模型选项见[配置参考](https://chang-lehung.github.io/zettcode/zh/guide/config)。

## 试一试

| 命令 | 用途 |
| --- | --- |
| [`/harness`](https://chang-lehung.github.io/zettcode/zh/guide/harness) | 浏览会话留下的工具和笔记；用 `/harness gen` 生成新工具。 |
| [`/usage`](https://chang-lehung.github.io/zettcode/zh/guide/usage) | 按模型、会话或日期查看项目的 token 用量。 |
| [`/code-review`](https://chang-lehung.github.io/zettcode/zh/guide/code-review) | 让另一个智能体评审未提交的改动。 |
| [`/bgagent`](https://chang-lehung.github.io/zettcode/zh/guide/daemons) | 把任务交给后台智能体。 |
| [`@名字`](https://chang-lehung.github.io/zettcode/zh/guide/messaging) | 联系本机其他会话，也可以是 [Codex 或 Claude Code](https://chang-lehung.github.io/zettcode/zh/guide/code-agents)。 |
| [`zettcode gateway start`](https://chang-lehung.github.io/zettcode/zh/guide/gateway) | 在网页上管理会话、后台智能体和群聊。 |

<p align="center">
  <img src="docs/public/demo/group.gif" width="800" alt="后台智能体在 ZettCode 群聊中回复" />
</p>

## 集成与贡献

- [Python SDK](https://chang-lehung.github.io/zettcode/zh/sdk/)、[HTTP API](https://chang-lehung.github.io/zettcode/zh/server/)、[TypeScript 客户端](https://chang-lehung.github.io/zettcode/zh/typescript/)
- [桌面端与移动端](https://chang-lehung.github.io/zettcode/zh/guide/app)
- 贡献说明见 [`AGENTS.md`](AGENTS.md) 和[架构文档](docs/internal/)。用 `uv sync` 安装工作区依赖，`make check` 检查改动，`make docs` 本地预览指南。

MIT · [许可证](LICENSE)
