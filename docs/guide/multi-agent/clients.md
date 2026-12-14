# Desktop, mobile, and editor clients

Connect to ZettCode from dedicated desktop and Android wrappers, inside Zed or VS Code, or programmatically over HTTP and TypeScript.

| Client | Transport | Where to start |
| --- | --- | --- |
| Desktop app (Electron) | Web gateway | [Desktop & Android apps](#desktop-and-android-apps) |
| Android app (WebView) | Web gateway | [Desktop & Android apps](#desktop-and-android-apps) |
| Zed editor (ACP preview) | Local `zettcode acp` | [Zed editor (ACP preview)](#zed-editor-acp-preview) |
| VS Code extension | HTTP server | [VS Code extension](/vscode/) |
| HTTP server | REST + SSE | [HTTP server](/server/) |
| TypeScript client | HTTP server | [TypeScript client](/typescript/) |
| Python SDK | In-process runtime | [Python SDK](/sdk/) |

## Desktop and Android apps

Both apps wrap the [Web gateway](/guide/multi-agent/gateway) directly rather than re-implementing a second UI. Opening a server loads that gateway's own page (chats, bots, groups, graph, logs, and model config), so upgrading the gateway updates the UI automatically.

| App | Platforms | Install or build |
| --- | --- | --- |
| Desktop (Electron) | macOS (Apple Silicon), Windows, Linux | Download `desktop-v<version>` installer, or run `make desktop` / `make desktop-package` |
| Android (Capacitor WebView) | Android | Download the [0.1.1 APK](https://github.com/Chang-LeHung/zettcode/releases/tag/zettcode-mobile-0.1.1), or run `make mobile` and `make mobile-apk` (requires `ANDROID_HOME`) |

Built debug APKs are written to `clients/mobile/android/app/build/outputs/apk/debug/`.

### First-launch OS prompts

- **macOS:** the app is ad-hoc signed, not notarized. Open it once, then allow it in **System Settings → Privacy & Security → Open Anyway**. If macOS reports the app as damaged (`desktop-v0.2.0`), clear the quarantine attribute:

```bash
xattr -dr com.apple.quarantine /Applications/ZettCode.app
```

- **Windows:** click **More info → Run anyway** on the SmartScreen prompt.

### Connect to a gateway

1. Start the gateway on a reachable address with a token:

```bash
zettcode gateway start --host 0.0.0.0 --token "$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
```

2. Allow the port through your firewall and note the host's LAN IP (do not use `127.0.0.1`).
3. Enter the bare origin URL in the app (e.g., `http://192.168.1.20:8765`, no trailing path).
4. Enter the gateway token once; the browser cookie persists for 30 days.

Neither app stores the token itself—the desktop app stores only your server list and last server, and Android stores the list in `localStorage`. Switch servers with **Server → Switch server…** (`Ctrl/Cmd+Shift+S`).

> The gateway serves plain HTTP. Place it behind TLS before exposing it outside a trusted LAN. To revoke all sessions, restart with a new token (`zettcode gateway restart --token <new-token>`).

### Limitations

- No background push notifications; notifications appear only while the window is open.
- External links open in your system browser on desktop, and inside the same WebView on Android (use Back to return to the server list).
- No QR code or deep-link pairing—enter or paste the server URL.
- No iOS app in this repository.

## Zed editor (ACP preview)

After configuring a model, register ZettCode as a [custom agent](https://zed.dev/docs/ai/external-agents) in Zed's `settings.json`:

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

Use the absolute path to `zettcode` if it is not on Zed's `PATH`. Open a local project and select **ZettCode** in the Agent Panel.

- Shell commands requiring confirmation show an approval prompt inside Zed.
- ZettCode tools read and write files on disk—save modified buffers before asking ZettCode to edit them.

### Preview scope and limits

- Accepts text and resource links (passed to the model as references, not auto-fetched).
- One workspace and one active turn per connection.
- Threads are saved as local ZettCode sessions, but Zed cannot reopen threads from earlier connections.
- If Zed sends MCP servers, extra root directories, a system prompt, or config options for a new thread, the preview rejects the request without creating a thread. Remove those fields from Zed's agent config; ZettCode's own MCP configuration still applies.
- SSH remote projects are not supported in this preview.

## Other clients and APIs

- **[VS Code extension](/vscode/):** chat sidebar backed by the local HTTP server, with editor context and diffs.
- **[HTTP server](/server/):** per-workspace REST and SSE API driving the ZettCode SDK.
- **[TypeScript client](/typescript/):** zero-dependency TypeScript client for the HTTP server.
- **[Python SDK](/sdk/):** embed ZettCode sessions directly in Python automation.
