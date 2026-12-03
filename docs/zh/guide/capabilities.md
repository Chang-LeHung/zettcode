# 它能做什么

## JIT harness

用 `/harness gen` 让模型写一个可复用的 Python 工具，例如找出仓库里的 `TODO` 并按文件分组。模型可以在同一轮里调用它，之后也能用 `/harness` 查看工具和笔记。[JIT harness →](/zh/guide/harness)

## 代码评审

提交前用 `/code-review`，也可以指定重点，例如 `/code-review src/api.py 里的错误处理`。另一个智能体会评审未提交的改动，然后发回结果。[代码评审 →](/zh/guide/code-review)

## 后台 agent

用 `/bgagent <任务>` 把耗时工作交给后台智能体。关掉终端后，会话仍可继续运行。命令行用法和权限级别见[后台 agent](/zh/guide/daemons)。

## 会话之间互发消息

在输入框敲 `@`，选中本机的另一个会话。智能体可以向它派任务或提问。[会话消息 →](/zh/guide/messaging)

## 群

用 `#名字` 指定群，消息会送达所有在线成员。在网关的 Chats 页面用 **New group** 建群，也可以让智能体创建。[群聊 →](/zh/guide/messaging#群聊)

## Graph 页面

在网关打开 **Graph** 查看智能体之间的消息。**Replay** 可以回放历史，不会重新发送消息。[关系图 →](/zh/guide/gateway#the-graph)

## 网页网关

运行 `zettcode gateway start`，在浏览器里管理会话和后台智能体。默认地址是 `127.0.0.1:8765`；从其他机器访问前，先看[网页网关](/zh/guide/gateway)的权限设置。另见[桌面端与手机端](/zh/guide/app)。

## Codex 与 Claude Code

安装 `zettcode[code-agents]`（或 `[all]`）和对应的 CLI，再到网关打开 **New → External agent**。外部智能体默认以 `full` 权限运行，启动前请查看[权限设置](/zh/guide/code-agents)。
