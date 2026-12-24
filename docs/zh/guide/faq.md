# 常见问题与排错

安装、模型连接、会话与终端显示问题的速查表。

## 安装失败或提示找不到 `zettcode`

- **Shell 报通配符错误**：请加引号 `uv tool install "zettcode[all]"`，否则 `zsh` 和 `fish` 会展开 `[all]`。
- **`command not found: zettcode`**：将 `uv tool install` 输出的 bin 目录加入 `PATH`。
- **从 0.3 升级后报 `ModuleNotFoundError`**：执行一次 `pip install --force-reinstall "zettcode[all]"`。

详见 [快速开始](/zh/guide/getting-started)。

## 启动显示 `no model` 或首次请求失败

- `No models configured` 表示 `~/.zettcode/config.toml` 中尚未配置 `[[models]]`，在终端运行 `/config` 即可交互添加。
- 连接失败通常是 `base_url` 填错：应填写 API 根地址（如 `https://api.deepseek.com` 或带 `/v1` 的地址），而非网页版聊天地址。

运行 `zettcode doctor` 检测连通性，详见 [配置上手与体检](/zh/guide/config/)。

## `ctx` 上下文占比过高

打开 `/context` 查看占用大头（通常是 `Tool output`）。优先按行范围读取大文件、关闭不用的 MCP 服务与 Skill，或运行 `/compact` 立即压缩早期对话（不会清屏）。详见 [上下文与 Token 用量](/zh/guide/config/context-and-usage)。

## 误中断了正在运行的请求

<kbd>Esc</kbd> 或 <kbd>Ctrl-C</kbd> 只会停止当前轮次并保留已完成的工作。输入 `/continue` 即可从中断处继续（同样适用于出错或触达输出上限后的续跑）。详见 [命令与 `@` 引用](/zh/guide/terminal/commands)。

## 找不到之前的会话

会话会实时追加到 `~/.zettcode/sessions/<workspace-key>/<session-id>/data.jsonl`。在对应工作区运行 `/resume` 按时间倒序浏览；跨目录恢复时加上 `-w <目录>`，如 `zettcode -r <id> -w <目录>`。详见 [会话与回退](/zh/guide/terminal/sessions)。

## Windows 注意事项

- 请使用 **Windows Terminal**，不要使用旧版控制台，否则按键事件无法正确解码。
- `safe` 模式在 Windows 上不做系统级沙箱隔离（仅自动放行已知只读命令），建议保持 `ask` 模式逐条确认。
- 暂不支持剪贴板粘贴图片，请直接传入文件路径。

详见 [审批与安全沙箱](/zh/guide/terminal/approvals)。

## 自动更新提示

启动时 ZettCode 会在后台检查 PyPI 新版本，并提供 **立即升级**、**跳过此版本** 与 **暂不**。升级完成后需重启生效。可通过 `[update] enabled = false` 关闭检查，或手动执行 `zettcode update`。

## 速查小贴士

| 现象 | 处理方式 |
| --- | --- |
| 配色异常 | 运行 `/theme dark` 或 `/theme light`；在 `config.toml` 的 `[ui] theme` 中持久化。详见 [主题、状态栏与宠物](/zh/guide/config/themes-and-ui)。 |
| 终端花屏 | 按 <kbd>Ctrl-L</kbd> 强制全屏重绘。 |
| 鼠标无法复制 | ZettCode 在拖选松开时自动复制；按住 <kbd>Shift</kbd> 或 <kbd>Option</kbd> 可临时使用终端原生选中。SSH 场景见 [快捷键与效率技巧](/zh/guide/terminal/shortcuts)。 |
| Skill、MCP 或插件未生效 | 失败不会中断会话。查看 `~/.zettcode/log/tui.log`，或在普通 Python 环境中直接 import 插件定位报错。 |
| 升级后仍显示旧版本 | 用 `which zettcode` 与 `zettcode --version` 排查是否被可编辑安装或 `PYTHONPATH` 覆盖。 |
| 如何退出 | 运行 `/quit`，或在左侧栏、对话区、右侧面板按 <kbd>Ctrl-D</kbd>；页面中焦点在文本输入框时 <kbd>Ctrl-D</kbd> 仍用于向后删除（`Ctrl-C` 用于中断当前轮次）。 |
| 提交 Bug 需附带的日志 | 附上 `~/.zettcode/log/tui.log` 与 `~/.zettcode/log/terminal.jsonl`（可设 `ZETTCODE_LOG_LEVEL=debug` 获取详细轨迹，分享前请先检查敏感信息）。 |
