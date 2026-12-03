# Token 用量

`/usage` 汇总当前工作区已保存会话中的用量，数据由模型服务商上报。状态行只显示当前会话的用量。两者都不是账单，实际费用请看服务商后台。

## 三个视图

用 `Tab` 或 `1`–`3` 切换 **Models**（模型）、**Sessions**（会话）和 **Calendar**（日历），按 `Esc` 或 `q` 关闭。

![`/usage` 的日历视图](/screens/usage-calendar.svg)

**Calendar** 是一张类似 GitHub 贡献图的热力图。颜色深浅反映当前工作区各活跃日之间的相对用量，不代表固定的 token 数。`←` / `→` 按周移动，`↑` / `↓` 按天移动。

**Models** 的输入、输出条使用不同的刻度。**Sessions** 的 token 条使用平方根刻度，让用量少的会话也能看见。比较实际用量时，直接看数字。

::: details Models 和 Sessions 截图
![`/usage` 的模型视图](/screens/usage-models.svg)

![`/usage` 的会话视图](/screens/usage-sessions.svg)
:::

## 统计口径

- **`in` + `out`** 是总量。输入每发送一次就计一次，后续调用重发的历史消息也算。
- **`cached`** 是输入中由服务商缓存提供的比例。没有输入或缓存数据上报不完整时显示横线。
- **`reasoning`** 是服务商上报的推理 token 数，已计入 `out`。
- **Requests** 统计记录了用量的模型调用次数，包括上下文压缩。
- **Sessions** 统计已保存的会话，不含子智能体的会话及其用量。分叉不会重复计算已有历史。
- **日期** 按本地时区统计。

首次打开会扫描已保存的会话，在 `~/.zettcode/sessions` 下对应项目的会话旁生成 `usage.json`。之后会复用索引；删除它后，下次打开会重建。
