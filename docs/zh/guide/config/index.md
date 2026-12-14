# 配置

ZettCode 启动时读取 `~/.zettcode/config.toml`。先配通一个模型连接，其余可选段省略即可保持默认值。

<DocCards :items="[
  { title: '模型与服务商', description: '切换模型、调整推理强度，并配置 OpenAI 兼容、DeepSeek 或 Anthropic 接口。', link: '/zh/guide/config/models' },
  { title: '上下文与用量', description: '用 /context 查看上下文窗口占用、调整压缩阈值，并用 /usage 统计工作区总用量。', link: '/zh/guide/config/context-and-usage' },
  { title: '项目指令与记忆', description: '用 AGENTS.md 约定项目规则，并启用跨会话的工作区记忆。', link: '/zh/guide/config/instructions-memory' },
  { title: '主题与界面', description: '选择内置或自定义配色方案，定制状态行显示项与终端宠物。', link: '/zh/guide/config/themes-and-ui' },
  { title: '配置参考', description: '完整的 config.toml 默认模板、所有模型键、可选设置与环境变量参考。', link: '/zh/guide/config/reference' }
]" />

## 配置文件与生效时机 {#files-and-precedence}

| 文件 | 用途 | 修改何时生效 |
| --- | --- | --- |
| `~/.zettcode/config.toml` | 模型连接与可选功能开关 | 重启 ZettCode（通过 `/config` 编辑的模型条目立即生效）。 |
| `~/.zettcode/.ztrc` | 预设命令行选项，每个非空行一个参数 | 下次启动会话时生效。 |
| `~/.zettcode/plugin-cli.json` | 插件命令行声明缓存 | 后台刷新（`prompt`、`doctor`、`--dry-run`、`daemon spawn` 同步刷新）；下次启动使用。 |
| `~/.zettcode/theme.toml` | 叠加在当前配色方案之上的自定义颜色覆盖 | 重启生效；`/theme` 可在运行中实时切换配色。 |
| `~/.zettcode/themes/<name>.toml` | 按名称选择的自定义配色方案 | 下次打开 `/theme` 时加载。 |
| `~/.zettcode/mcp.json` | 用户级 MCP 工具服务器定义 | 修改后重启生效。 |
| `AGENTS.md` | 工作区及其上层目录中的项目规则 | 每次请求前重新读取。 |

`~` 表示用户主目录（Windows 上通常为 `C:\Users\<用户名>`）。配置与工作区相互独立：使用 `zettcode -w /path/to/project` 指定工作区，或直接在项目目录中启动 `zettcode`。相对工作区路径按启动目录解析。

### 命令行预设（`.ztrc`）

`~/.zettcode/.ztrc` 将预设选项按行前置到会话命令行之前，因此手动传入的命令行参数会覆盖它。空行和 `#` 开头的注释行会被忽略。文件不按 Shell 语法解析引号，含空格的路径直接占一行即可。只放选项——如果某行被解析为子命令，整个文件会被忽略。该文件仅作用于会话启动，不影响 `daemon`、`broker`、`gateway` 和 `plugin`。

### 替换默认配置文件

设置 `ZETTCODE_CONFIG` 可在不改动 `~/.zettcode/config.toml` 的情况下加载另一份完整配置：

::: code-group

```bash [macOS / Linux]
ZETTCODE_CONFIG="$HOME/.zettcode/deepseek.toml" zettcode -w /path/to/project
```

```powershell [Windows]
$env:ZETTCODE_CONFIG = "$HOME/.zettcode/deepseek.toml"
zettcode -w C:\projects\api
Remove-Item Env:ZETTCODE_CONFIG
```

:::

所选文件会**完全替代**默认配置，两者不会合并。

## 使用 `/config` 交互式配置 {#interactive-setup}

运行 `/config` 可直接在终端中添加、编辑或删除 `config.toml` 中的模型条目：

```text
Models
~/.zettcode/config.toml
 ▸ 1. DeepSeek Pro (current)   deepseek-v4-pro · chat · https://api.deepseek.com
   2. DeepSeek Flash           deepseek-flash · chat · https://api.deepseek.com
   + Add a model               choose the API, then the model
```

选择 **Add a model**，再选择接口协议（`chat`、`responses` 或 `anthropic`），即可在一张表单中填写所有字段：

![/config 添加模型的表单：模型 ID、Token、地址、显示名称、上下文窗口和压缩比例分别位于各自输入框中](/screens/config-form.svg)

- **导航与提交：** `Tab` / `↓` 与 `Shift-Tab` / `↑` 在字段间切换，点击任意输入框即可聚焦。`Enter` 一次保存全部字段；`Esc` 退回上一步且不写入任何内容。
- **必填项：** 只有 **Model id** 为必填。本地服务（Ollama、LM Studio、vLLM）或依赖环境变量 `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` 时可将 **Token** 留空。
- **密钥隐私：** Token 以圆点掩码输入，在 `/config` 和 `/config list` 中永不回显。编辑已有模型时将 **Token** 留空即保持原值不变。
- **开关与操作：** 用 `←` / `→` 或 `Space` 切换 **Images**（`multimodal`）、**Web search**（`web_search`）和 **API**。选择 **Use this model** 可保存并立即切换，选择 **Remove** 可删除条目。

### 单行 `/config` 命令

直接通过参数传入已知字段，未传入的字段仍可在表单中补全：

```text
/config add --model deepseek-chat --token sk-... --url https://api.deepseek.com
/config add --api anthropic --model claude-sonnet-4-5          # 其余字段在表单中填写
/config add --api chat --url https://llm.example/v1 --model big --token sk-... --context 1m --compact 60
/config remove 3                                               # 也可按名称删除：/config remove "My model"
/config list                                                   # 列出模型与限制，不显示 Token
```

| 选项 | 说明 |
| --- | --- |
| `--model ID` | 接口要求的模型 ID。 |
| `--token KEY` | API 密钥；省略后在隐藏输入框中填写或留空。 |
| `--url URL` | 接口根地址；省略则使用对应协议的默认地址。 |
| `--api chat\|responses\|anthropic` | 协议类型（默认为 `chat`）。 |
| `--name SHOWN` | 顶栏和 `/model` 中展示的名称（`display_model`）。 |
| `--multimodal` | 启用图像输入。 |
| `--context TOKENS` | 上下文窗口大小（支持 `200000`、`200k`、`1m`，不小于 1,000）。 |
| `--compact PERCENT` | 自动压缩触发比例（`75` 或 `75%`，大于 0 且不超过 100）。 |
| `--temperature T` | 采样温度（`0`–`2`；`anthropic` 为 `0`–`1`）。 |
| `--web-search` | 开启服务端联网搜索（DeepSeek 仅支持 `--api anthropic`）。 |
| `--search-tool TYPE` | 指定联网搜索工具类型（隐含 `--web-search`）。 |

::: tip 尽量不要在命令行里直接传 `--token`
输入框中的命令会保留在内存历史记录（`↑`）中直到退出。建议省略 `--token`，改在隐藏表单字段中输入密钥。
:::

### `/config` 如何修改 `config.toml`

- 只改写 `[[models]]` 表；其他配置表、排版和未编辑条目之外的注释全部原样保留。
- 写入前先校验结果，若有错误则不落盘。
- 新增与编辑的模型立即生效，无需重启；删除当前使用中的模型会自动切换到相邻条目，且不允许删除最后一个模型。
- 新建文件默认仅所有者可读。若文件使用行内数组 `models = [ ... ]`，需手动编辑。

## 检查连接 {#checking-the-connection}

启动校验与 `zettcode --dry-run` 只检查 TOML 语法、类型和键名，**不会**访问任何远程 API。要端到端测试已配置的模型，请运行：

```bash
zettcode doctor
```

`zettcode doctor` 会向配置中的每个模型发送一条简短测试请求，输出是否响应、耗时或失败原因；只要有任一模型未通过，退出码即为 `1`。

如果首次请求失败，请依次排查：

1. 确认 `model` 是目标接口实际支持的精确模型 ID。
2. 确认 `base_url` 与服务商文档中的 API 根地址一致（包括是否需要 `/v1`）。
3. 确认 API 密钥归属该接口，且账号具有可用额度。
4. 确认协议标记（`chat`、`responses_api`、`anthropic`）及 `multimodal` 与接口能力一致。

在 ZettCode 之外直接测试 DeepSeek 接口：

::: code-group

```bash [macOS / Linux]
curl https://api.deepseek.com/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -d '{"model":"deepseek-v4-pro","messages":[{"role":"user","content":"Reply with OK."}]}'
```

```powershell [Windows]
$headers = @{ Authorization = "Bearer $env:OPENAI_API_KEY" }
$body = @{
    model = "deepseek-v4-pro"
    messages = @(@{ role = "user"; content = "Reply with OK." })
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Uri "https://api.deepseek.com/chat/completions" `
    -Method Post -Headers $headers -ContentType "application/json" -Body $body
```

:::

该命令会发起一次小额计费请求，切勿将认证头或 Shell 历史贴入 Issue。

## 常见配置错误 {#common-mistakes}

| 现象 | 排查要点 |
| --- | --- |
| `No models configured` | 通过 `/config` 或 `config.toml` 添加 `[[models]]` 条目，或导出 `models` 插件可识别的厂商密钥（`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`、`ZAI_API_KEY`）。 |
| `Missing token for model ...` | 在模型条目中填写 `token`，或在启动终端导出 `OPENAI_API_KEY`（`anthropic = true` 时为 `ANTHROPIC_API_KEY`）。占位符字符串会在调用 API 时失败。 |
| `Unknown config keys ...` | 对照[配置参考](/zh/guide/config/reference)检查键名拼写，例如应写 `model` 而非 `model_name`。 |
| `must be bool` / `must be int` | 使用不带引号的 TOML 字面量：写 `true` 而非 `"true"`，写 `1000000` 而非 `"1000000"`。 |
| `Invalid config file ...` | 按解析器报错行号修复 TOML 语法（引号、表头、重复键）。 |
| `cannot use both APIs` | 同时设置了 `anthropic` 和 `responses_api`，只保留其中之一。 |
| `HTTP 401` / `HTTP 403` | 检查该条目的 `token` 或对应 API 的环境变量。 |
| `HTTP 404` | 对照服务商文档检查 `model` 与 `base_url`。 |
| `HTTP 429` / `HTTP 5xx` | 服务商限流或故障，ZettCode 在报错前已自动重试。 |
| `Processing` 提示 `nothing from the model for …` | 推理模型长时间思考属正常现象；如确已卡住，按 `Esc` 中断。 |
| 接口拒绝模型或协议 | 核对接口模型 ID（而非 `display_model`）及协议设置（`responses_api` 或 `anthropic`）。 |
| 拒绝附带图片 | 切换到支持视觉的模型并为其开启 `multimodal = true`。 |

手动修改 `config.toml` 后请重启 ZettCode。会话、显示与 MCP 排查请见[常见问题](/zh/guide/faq)。
