<script setup>
const startCards = [
  {
    title: "快速开始",
    description: "5 分钟完成安装、连接模型，并跑通你的第一个编码任务。",
    link: "/zh/guide/getting-started",
    badge: "入门",
  },
  {
    title: "核心工作流实战",
    description: "直接上手 JIT harness、/code-review 评审闭环、/bgagent、/swarm 与网页网关。",
    link: "/zh/guide/workflows",
  },
];

const topicCards = [
  {
    title: "终端与核心工作流",
    description: "斜杠命令、@ 引用、会话回退与导出、命令审批、safe 沙箱与 JIT 工具生成。",
    link: "/zh/guide/terminal/commands",
  },
  {
    title: "外部引擎集成",
    description: "在同一终端直接驱动 Claude Code、Codex 与 Antigravity CLI，或作为后台 daemon 托管。",
    link: "/zh/guide/external-harnesses/",
    badge: "Claude · Codex · AGY",
  },
  {
    title: "多智能体与多端协同",
    description: "使用 /bgagent 派发后台任务、/swarm 组织协作组、在 Graph 追踪流量，以及桌面端/手机端。",
    link: "/zh/guide/multi-agent/daemons",
  },
  {
    title: "配置与模型",
    description: "多服务商模型、推理强度、上下文压缩、AGENTS.md 规则、主题定制与 config.toml 全量参考。",
    link: "/zh/guide/config/",
  },
  {
    title: "扩展与插件开发",
    description: "接入 Skills 与 MCP 服务，管理内置插件，或用 Python 插件 API 编写自己的扩展。",
    link: "/zh/guide/extend/plugins",
  },
  {
    title: "SDK、服务器与客户端",
    description: "通过 Python SDK、HTTP 服务器、TypeScript 客户端、VS Code 扩展或 Zed ACP 集成 ZettCode。",
    link: "/zh/sdk/",
  },
];
</script>

# 使用指南

ZettCode 是面向开发者的终端编码智能体与多智能体工作台。本指南按任务组织，覆盖从快速上手、外部引擎接入、多智能体协同到深度配置与插件开发的完整内容。

<DocCards :items="startCards" :columns="2" />

## 按主题浏览

<DocCards :items="topicCards" :columns="2" />

## 常用直达

| 如果你想… | 前往 |
| --- | --- |
| 查询斜杠命令或命令行参数 | [命令与 `@` 引用](/zh/guide/terminal/commands) |
| 配置命令审批与 `safe` 沙箱边界 | [审批与安全沙箱](/zh/guide/terminal/approvals) |
| 在终端里切换 Claude Code、Codex 或 AGY | [前台会话与命令适配](/zh/guide/external-harnesses/foreground) |
| 提交前跑一轮独立只读代码评审 | [代码评审闭环](/zh/guide/terminal/code-review) |
| 查看上下文占比或 Token 消耗 | [上下文与 Token 用量](/zh/guide/config/context-and-usage) |
| 在 Python 或服务中嵌入 ZettCode | [Python SDK](/zh/sdk/) · [HTTP 服务器](/zh/server/) |
| 排查安装、连接或终端显示问题 | [常见问题与排错](/zh/guide/faq) |

提交 [问题反馈](https://github.com/Chang-LeHung/zettcode/issues) 时，请附上操作系统、终端类型、`zettcode --version` 输出与复现步骤。
