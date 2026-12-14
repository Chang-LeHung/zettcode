# 桌面端、手机端与编辑器客户端

通过桌面与安卓应用壳、Zed 或 VS Code 编辑器，或 HTTP 与 TypeScript 接口连接 ZettCode。

| 客户端 | 连接方式 | 入口 |
| --- | --- | --- |
| 桌面端（Electron） | 网页网关 | [桌面端与安卓应用](#desktop-and-android-apps) |
| 安卓端（WebView） | 网页网关 | [桌面端与安卓应用](#desktop-and-android-apps) |
| Zed 编辑器（ACP 预览） | 本地 `zettcode acp` | [Zed 编辑器（ACP 预览）](#zed-editor-acp-preview) |
| VS Code 扩展 | HTTP 服务器 | [VS Code 扩展](/zh/vscode/) |
| HTTP 服务器 | REST + SSE | [HTTP 服务器](/zh/server/) |
| TypeScript 客户端 | HTTP 服务器 | [TypeScript 客户端](/zh/typescript/) |
| Python SDK | 进程内运行时 | [Python SDK](/zh/sdk/) |

## 桌面端与安卓应用 {#desktop-and-android-apps}

两者均为[网页网关](/zh/guide/multi-agent/gateway)的轻量窗口壳，而非独立重写的前端。打开服务器即加载该网关自身页面（会话、机器人、群聊、关系图、日志与模型配置），升级网关即可获得最新界面。

| 应用 | 平台 | 获取或构建 |
| --- | --- | --- |
| 桌面端（Electron） | macOS（Apple Silicon）、Windows、Linux | 下载 `desktop-v<版本>` 安装包，或运行 `make desktop` / `make desktop-package` |
| 安卓端（Capacitor WebView） | Android | 下载 [0.1.1 APK](https://github.com/Chang-LeHung/zettcode/releases/tag/zettcode-mobile-0.1.1)，或运行 `make mobile` 与 `make mobile-apk`（需配置 `ANDROID_HOME`） |

本地构建的 debug APK 输出在 `clients/mobile/android/app/build/outputs/apk/debug/`。

### 首次启动系统提示

- **macOS：** 应用为 ad-hoc 签名、未公证。首次启动被拦后，前往 **系统设置 → 隐私与安全性** 点击 **仍要打开**。若提示“App 已损坏”（`desktop-v0.2.0`），移除隔离属性：

```bash
xattr -dr com.apple.quarantine /Applications/ZettCode.app
```

- **Windows：** 在 SmartScreen 弹窗中点击 **更多信息 → 仍要运行**。

### 连接到网关

1. 在设备可达的地址上启动带 token 的网关：

```bash
zettcode gateway start --host 0.0.0.0 --token "$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
```

2. 在防火墙放行对应端口，使用主机局域网 IP（不要填 `127.0.0.1`）。
3. 在应用中输入裸地址（如 `http://192.168.1.20:8765`，不要附带路径）。
4. 输入一次网关 token，浏览器 cookie 有效期 30 天。

两个应用自身均不存储 token：桌面端仅保存服务器列表和上次连接项，安卓端保存在 `localStorage`。通过 **Server → Switch server…**（`Ctrl/Cmd+Shift+S`）切换服务器。

> 网关使用明文 HTTP。离开可信局域网前请前置 TLS。如需让全部设备退出登录，用新 token 重启网关（`zettcode gateway restart --token <新令牌>`）。

### 限制

- 无后台推送服务，仅在窗口打开时展示通知。
- 桌面端外部链接用系统浏览器打开；安卓端在同一 WebView 中打开（按返回键回到服务器列表）。
- 不支持扫码或深链配对，需手动输入或粘贴地址。
- 本仓库不包含 iOS 应用。

## Zed 编辑器（ACP 预览） {#zed-editor-acp-preview}

配置好模型后，在 Zed 的 `settings.json` 中将 ZettCode 注册为[自定义 agent](https://zed.dev/docs/ai/external-agents)：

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

若 Zed 找不到 `zettcode`，请将 `command` 改为绝对路径。打开本地项目并在 Agent Panel 中选择 **ZettCode**。

- 需要确认的 shell 命令会在 Zed 内弹出审批提示。
- ZettCode 工具直接读写磁盘文件，交办修改前先保存未保存的缓冲区。

### 预览范围与限制

- 支持文本和资源链接（作为引用传给模型，不自动抓取）。
- 单连接仅绑定一个工作区，同一时间仅运行一轮对话。
- 线程保存在 ZettCode 本地会话中，但 Zed 无法重新打开先前连接的线程。
- 若 Zed 为新线程传入 MCP 服务器、额外根目录、系统提示或配置项，预览版会拒绝请求且不创建线程。请从 Zed 的该 agent 配置中移除这些字段；ZettCode 自身的 MCP 配置仍然生效。
- 暂不支持 SSH 远程项目。

## 其他客户端与接口

- **[VS Code 扩展](/zh/vscode/)：** 基于本地 HTTP 服务器的聊天侧边栏，集成编辑器上下文与 diff。
- **[HTTP 服务器](/zh/server/)：** 按工作区提供驱动 ZettCode SDK 的 REST 与 SSE 接口。
- **[TypeScript 客户端](/zh/typescript/)：** 零运行时依赖的 HTTP 服务器 TypeScript 客户端。
- **[Python SDK](/zh/sdk/)：** 在 Python 自动化脚本中直接嵌入 ZettCode 会话。
