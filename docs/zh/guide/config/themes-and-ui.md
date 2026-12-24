# 主题与界面

自定义 ZettCode 的配色方案、顶栏与状态行显示项，以及终端宠物。

## 主题与配色方案 {#themes}

未指定主题时，ZettCode 会尝试检测终端背景色，自动选择内置深色或浅色配色，并将页面背景交由终端本身渲染。

### 内置配色方案 {#builtin-palettes}

ZettCode 内置 16 套命名配色方案：

| 深色 | 浅色 |
| --- | --- |
| `catppuccin-mocha`、`tokyo-night`、`nord`、`gruvbox-dark`、`rose-pine`、`kanagawa`、`dracula`、`one-dark`、`solarized-dark`、`github-dimmed`、`ayu-mirage` | `catppuccin-latte`、`rose-pine-dawn`、`gruvbox-light`、`solarized-light`、`github-light` |

- 运行 `/theme <名称>`（如 `/theme nord`）立即切换。
- 输入 `/theme `（带空格）打开菜单，用 `↑` / `↓` 浏览时整个界面会**实时预览**。按 `Enter` 确认，按 `Esc` 恢复原方案。
- 所有命名配色（包括显式选择的 `dark` 和 `light`）都会绘制自己的页面背景色。
- 确认选择后，ZettCode 会自动将 `theme = "<名称>"` 写入 `~/.zettcode/config.toml` 的 `[ui]` 表中，下次启动即直接以该配色渲染，避免闪屏：

```toml
[ui]
theme = "nord"
```

### 侧边栏与 Bot 面板图标 {#icons}

工作区侧边栏与 Bot 任务面板默认使用 Nerd Font 图标（VS Code Codicons、Font Awesome 与 Octicons，与 `git-status` 插件一致）。若终端未安装 Nerd Font 字体，可在 `~/.zettcode/config.toml` 的 `[ui]` 段切换为精简的单宽 Unicode 回退集：

```toml
[ui]
icons = "unicode"   # "nerd"（默认）或 "unicode"
```

### 自定义配色方案 {#custom-palettes}

在 `~/.zettcode/themes/<名称>.toml`（名称由字母、数字、`.`、`_`、`-` 组成）创建文件，下次打开 `/theme` 即可直接选择，无需重启。可附带单行 `description` 显示在菜单旁：

```toml
description = "warm and low-contrast"
base = "dark"            # 未指定颜色的回退基准

[ui]
surface_alt = "#3a322b"          # 省略 `background` 以保留终端自身背景
accent = "#e0a458"
```

若文件名与内置方案同名，则会覆盖该内置方案（`dark` 与 `light` 不可覆盖）。

### 全局颜色覆盖（`theme.toml`） {#theme-toml}

如需在任意生效配色之上叠加自定义颜色，可创建独立文件 `~/.zettcode/theme.toml`（不要把这些段写进 `config.toml`）：

```toml
base = "dark"                  # dark 或 light，默认为 dark

[ui]
accent = "#a7c080"
accent_bright = "#83c092"
surface_side = "#393a44"       # /btw 旁白消息背景
surface_peer = "#313244"       # 会话间消息背景
# background = "#232a2e"      # 保持注释以沿用终端背景

[tools]
read = "#89b4fa"
shell = "#fab387"
web-search = "#89b4fa"     # 服务商托管联网搜索
ask-user = "#89b4fa"       # 交互式用户提问行

[code]
keyword = "#e58fa8"
string = "#9bddad"
comment = "#6d7a70"
number = "#d8b46a"
function = "#7fb7d8"
builtin = "#b8a6e0"
inline = "#9bddad"            # Markdown 行内代码
```

仅列出需要改动的键即可，其余颜色自动继承自 `base` 或 `[ui] theme`。`theme.toml` 优先于自动深浅检测；运行期间仍可用 `/theme` 临时切换配色。

### 颜色键参考

| 分组 | 可配置键 |
| --- | --- |
| `ui` | `background`、`surface`、`surface_alt`、`surface_side`、`surface_peer`、`text`、`muted`、`subtle`、`accent`、`accent_bright`、`warning`、`error`、`diff_added`、`diff_removed`、`diff_added_fill`、`diff_removed_fill`、`diff_added_emphasis_fill`、`diff_removed_emphasis_fill`、`border`、`focus`、`selection` |
| `tools` | `read`、`search`、`image`、`write`、`delete`、`shell`、`plan`、`subagent`、`message`、`web-search`、`ask-user` |
| `code` | `inline`、`text`、`keyword`、`string`、`comment`、`number`、`function`、`builtin`、`operator`、`punctuator` |

- 颜色值必须使用带引号的六位十六进制字符串（如 `"#83c092"`），不要使用颜色英文名、三位十六进制或 `"None"`；保留透明背景请直接省略 `background`。
- 未设置 `diff_added` / `diff_removed` 时跟随 `accent` / `error`；未设置 `diff_*_fill` 与 `diff_*_emphasis_fill` 时自动基于行色混合生成行级与词级 diff 高亮底色。

## 状态行 {#status-line}

状态行左侧显示运行状态与实时指标，右侧每五秒轮换显示一条可用快捷键提示：

| 显示项 | 含义 |
| --- | --- |
| `●` / 闪烁 `✦` | 空闲 / 请求执行中。 |
| `ready`、`running` | 当前状态或临时提示。 |
| `· deny`、`· safe`、`· full` | 当前 Shell 权限等级（为 `ask` 时隐藏）。 |
| `↑18.4k ↓900` | 本会话累计输入与输出 token。 |
| `71.2% cached` | 服务商缓存命中的输入占比。 |
| `74 tok/s` | 平均生成速度。 |
| `ctx 12.3%` | 最近一次请求的上下文窗口占用率。 |

### 自定义显示项（`/statusline`）

运行 `/statusline` 逐项开关顶栏、状态行及回合结束行的显示元素：

![/statusline 面板：上方实时预览顶栏与状态行，下方为各命名显示项的开关](/screens/statusline.svg)

用 `↑` / `↓` 移动光标，`←` / `→` 切换开关，按 `Enter` 保存（`Esc` 取消）。也可以通过命令行直接切换（`/statusline hide ctx speed`、`/statusline show all`），或在 `~/.zettcode/config.toml` 的 `[statusline]` 段中配置：

```toml
[statusline]
ctx = false
```

除 `pet`、`turn-calls` 与 `turn-tools`（默认 `false`）外，其余项默认全部显示。终端过窄时，状态行依次隐藏 `speed`、`cache`、`tokens`，优先保留 `ctx`。完整项名列表见[配置参考](/zh/guide/config/reference)。

## 终端宠物 {#the-pet}

在 `config.toml` 的 `[statusline]` 下设置 `pet = true`，或在 `/statusline` 面板中打开 `pet` 开关即可启用终端宠物。运行 `/pet` 从 13 种宠物中选择，或直接运行 `/pet <名称>`（如 `/pet whale`）切换：

![/pet 面板：左侧列出 13 种宠物并标出当前选中项，右侧舞台展示该宠物](/screens/pets.svg)

- 按 `Enter` 确认选择，按 `Esc` 恢复原有宠物。
- 用鼠标拖动宠物可调整位置，坐标自动保存到 `config.toml` 的 `ui.pet_position`。
- 终端宽度小于 80 列时自动隐藏宠物。
