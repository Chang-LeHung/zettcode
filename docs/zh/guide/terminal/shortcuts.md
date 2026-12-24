# 快捷键与交互

终端界面的键盘与鼠标速查表，以及进阶交互特性。

输入框遵循 Readline 键位。按键归属取决于当前焦点：面板打开时，`Enter` 确认选择，`Esc` 关闭面板。

## 键盘速查

### 发送与补全

| 按键 | 作用 |
| --- | --- |
| <kbd>Enter</kbd> | 发送草稿或执行斜杠命令。 |
| <kbd>Alt</kbd>+<kbd>Enter</kbd>、<kbd>Shift</kbd>+<kbd>Enter</kbd> | 插入换行（`Alt+Enter` 全平台可用；`Shift+Enter` 需终端支持）。 |
| <kbd>Tab</kbd> / <kbd>Shift</kbd>+<kbd>Tab</kbd> | 补全斜杠命令，或确认面板/菜单中的高亮项。 |

### 编辑

| 按键 | 作用 |
| --- | --- |
| <kbd>Ctrl</kbd>+<kbd>A</kbd> / <kbd>Ctrl</kbd>+<kbd>E</kbd>、<kbd>Home</kbd> / <kbd>End</kbd> | 移至行首 / 行尾。 |
| <kbd>Ctrl</kbd>+<kbd>B</kbd> / <kbd>Ctrl</kbd>+<kbd>F</kbd>、<kbd>←</kbd> / <kbd>→</kbd> | 移动一个字符。 |
| <kbd>Alt</kbd>+<kbd>B</kbd> / <kbd>Alt</kbd>+<kbd>F</kbd>、<kbd>Ctrl</kbd>+<kbd>←</kbd> / <kbd>Ctrl</kbd>+<kbd>→</kbd> | 移动一个词。 |
| <kbd>Ctrl</kbd>+<kbd>Home</kbd> / <kbd>Ctrl</kbd>+<kbd>End</kbd>、<kbd>Alt</kbd>+<kbd>&lt;</kbd> / <kbd>Alt</kbd>+<kbd>&gt;</kbd> | 移至整段草稿开头 / 结尾。 |
| <kbd>Ctrl</kbd>+<kbd>U</kbd> / <kbd>Ctrl</kbd>+<kbd>K</kbd> | 删除至行首 / 行尾。 |
| <kbd>Ctrl</kbd>+<kbd>W</kbd> / <kbd>Alt</kbd>+<kbd>Backspace</kbd>、<kbd>Alt</kbd>+<kbd>D</kbd> | 删除前一个 / 后一个词。 |
| <kbd>Ctrl</kbd>+<kbd>Z</kbd> / <kbd>Ctrl</kbd>+<kbd>_</kbd> | 撤销上次编辑。 |
| <kbd>↑</kbd> / <kbd>↓</kbd> | 在多行草稿间移动，到达边界后翻阅历史输入。 |
| <kbd>Ctrl</kbd>+<kbd>P</kbd> / <kbd>Ctrl</kbd>+<kbd>N</kbd> | 直接翻阅历史输入。 |
| <kbd>Ctrl</kbd>+<kbd>R</kbd> | 向后搜索历史输入。 |

### 导航与外壳控制

| 按键 | 作用 |
| --- | --- |
| <kbd>Ctrl</kbd>+<kbd>C</kbd> | 复制并清除选区；无选区时停止运行中的请求；空闲时清空草稿。 |
| <kbd>Ctrl</kbd>+<kbd>D</kbd> | 在任何焦点下退出 ZettCode：左侧栏、对话区或右侧面板；打开的页面里若焦点在文本输入框，仍用于向后删除。后台会话仍在工作时会先确认。可用 `/keybinds` 重新绑定。 |
| <kbd>Ctrl</kbd>+<kbd>L</kbd> | 重绘屏幕。 |
| <kbd>Ctrl</kbd>+<kbd>T</kbd> | 展开或收起最新一段思考块。 |
| <kbd>Ctrl</kbd>+<kbd>O</kbd> | 折叠或展开对话中的工具调用输出。 |
| <kbd>Ctrl</kbd>+<kbd>V</kbd> | 粘贴剪贴板图片（插入 `[image #N]`）。文本粘贴请使用终端默认快捷键。 |
| <kbd>Page Up</kbd> / <kbd>Page Down</kbd> | 滚动对话区并保持输入框焦点。 |
| <kbd>Alt</kbd>+<kbd>↑</kbd> / <kbd>Alt</kbd>+<kbd>↓</kbd>（或 <kbd>Ctrl</kbd>+<kbd>↑</kbd> / <kbd>Ctrl</kbd>+<kbd>↓</kbd>） | 跳转到上一条/下一条发给本会话的消息（你发出的，或其他会话、外部发送者发来的）；存在排队 follow-up 时改为浏览该列表。 |
| <kbd>Esc</kbd> | 回到底部、关闭面板/菜单、取消高亮 follow-up，或停止运行中的请求。 |

### 请求运行期间

macOS 的 `Option`（`⌥`）对应 Linux/Windows 的 `Alt`。

| 按键 | 作用 |
| --- | --- |
| <kbd>Enter</kbd> | 弹出 Follow up / Steer 选择（或确认当前高亮项）。 |
| <kbd>F</kbd> / <kbd>S</kbd> | 直接选择 **Follow up** 或 **Steer**（`Esc` 保留草稿）。 |
| <kbd>Option</kbd>+<kbd>↑</kbd> / <kbd>Option</kbd>+<kbd>↓</kbd> | 进入 follow-up 队列，或将高亮项上移/下移一位。 |
| <kbd>↑</kbd> / <kbd>↓</kbd> | 在 follow-up 列表中移动高亮（过末尾按 `↓` 返回输入框）。 |
| <kbd>Enter</kbd>（高亮 follow-up 时） | 将该条取回输入框编辑；重新发送后回到原位。 |
| <kbd>Delete</kbd> / <kbd>Backspace</kbd>（高亮 follow-up 时） | 删除该条 follow-up。 |
| <kbd>Esc</kbd> | 取消 follow-up 高亮；否则停止请求（排队中的 follow-up 会保留挂起）。 |

### 回答模型提问

| 按键 | 作用 |
| --- | --- |
| <kbd>↑</kbd> / <kbd>↓</kbd> | 在提供的选项间移动。 |
| <kbd>Enter</kbd> | 选中、勾选/取消、提交多选，或发送已输入的自定义回答。 |
| 直接打字 | 切换为自定义文本回答（选项自动折叠，按 `↑`/`↓` 可唤回）。 |
| <kbd>Esc</kbd>、<kbd>Ctrl</kbd>+<kbd>C</kbd> | 拒绝回答并通知模型。 |

### 鼠标

| 操作 | 效果 |
| --- | --- |
| 滚轮 | 滚动对话区（可通过 `transcript.mouse_scroll_speed` 调速）。 |
| 左键单击可折叠标题或内容行 | 松开时切换折叠状态（需无拖动且无修饰键）。 |
| 在对话区、面板、头部或状态行拖动 | 选中文字并在松开时自动复制（拖出边缘可继续扩展选区）。 |
| 双击 | 选中并复制整行，不会重复触发折叠切换。 |
| <kbd>Shift</kbd>+单击 | 扩展当前选区。 |

按住终端自带修饰键（通常为 <kbd>Shift</kbd> 或 <kbd>Option</kbd>/<kbd>Alt</kbd>）可绕过 ZettCode 使用终端原生选区。

## 请求运行时输入 {#typing-while-running}

模型工作期间发送消息会弹出投递方式选择：

```text
You sent a message while ZettCode is working. What should it do?

› then open a pull request

▸ 1. Follow up  send it after this request finishes (f)
  2. Steer      hand it to the agent now; it replaces the rest of the current task (s)

enter choose · f follow up · s steer · esc keep editing the draft
```

仅有一种合法行为时（如 `/compact` 无法引导），ZettCode 会直接排队而不弹窗。

- **Steer（`↳ steer`）**：最多排队 8 条引导指令。智能体在下一个安全点读取指令并放弃当前任务剩余部分，但不会撤销已完成的文件修改。智能体读取后无法再修改。
- **Follow up（`• follow-up`）**：最多排队 8 条后续消息，在当前轮次正常结束后按顺序逐条发出。可使用上表快捷键调整顺序、编辑或删除。

按 `Esc` 中断请求时，排队中的 follow-up 不会丢失也不会立即发出，而是转为挂起状态（`held until your next reply completes`）。使用 `/new`、`/resume` 或 `/fork` 切换会话时，未发出的 follow-up 和未被读取的 steer 会退回输入框作为草稿。

## 旁路提问（`/btw`）

`/btw <问题>` 发起一次性旁路提问，答案显示在输入框下方可滚动的面板里。即使主轮次正在运行，也会立即开始。模型能看到提问时已保存的对话历史，工具仅用于读取和搜索文件。

- 同时只能运行一个旁问；上一问结束后，新问题会替换面板里的旧答案。
- 问答不会保存，也不会出现在主对话区。模型服务商仍可能对此请求计费，但它不影响主对话的上下文和用量统计。
- 按 `Esc` 关闭面板；如果旁问还在生成，也会一并取消，不影响主轮次。
- `Ctrl+C` 优先停止主轮次；主轮次空闲时，停止正在生成的旁问。清空、切换会话或退出时，面板会消失，正在运行的旁问也会停止。

## 图片与大段粘贴

- **图片**：按 `Ctrl+V` 读取剪贴板图片（PNG、JPEG、WebP、GIF），在光标处插入 `[image #N]` 芯片，与文字保持相对顺序。经 `ssh` 远程使用时无法读取本机剪贴板——请先传文件到服务器再用 `@路径` 引用。恢复会话仅显示芯片占位符。`multimodal = false` 的模型会拒绝附图（见[模型配置](/zh/guide/config/models)）。
- **大段粘贴**：粘贴超过 512 字符或高度超出输入框上限的文本会折叠为 `[pasted text N chars]` 芯片；按一次 `Backspace` 整块删除，发送时自动展开原文。

## 通过 `ssh` 复制 {#copying-over-ssh}

在远程服务器上，选区通过 OSC 52 写入本地剪贴板；确认提示显示 `sent`（程序无法检测终端是否真正接收）。

- 若已配置 X11/显示转发且希望写入服务器剪贴板，请设置 `ZETTCODE_CLIPBOARD=system`。
- 若所用终端忽略 OSC 52，请按住终端自身修饰键（<kbd>Shift</kbd> 或 <kbd>Option</kbd>）拖动复制。
