<p align="center">
  <img src="harness/api/web/logo-light.svg" width="88" height="88" alt="Mini Harness 标志">
</p>
<h1 align="center">Mini Harness</h1>
<p align="center">轻量 Agent 运行时，用一个 Bash 工具操作桌面与浏览器，支持跨会话记忆。</p>
<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>
<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#运行流程">运行流程</a> ·
  <a href="#记忆管理">记忆管理</a> ·
  <a href="#文档">文档</a>
</p>

## 快速开始

当前为 Node.js + TypeScript 迁移预览版。使用 Node.js 22.16 或更高版本（推荐 24）和 npm，在仓库根目录运行。

```bash
npm ci
npx mini-harness
```

首次安装会自动编译，之后只需第二行。启动、构建和 Worker 均不需要 Python。包尚未发布到公共 npm 仓库，请从源码或本地安装包启动。

**旧版仍在运行时**，运行 `npx mini-harness --preview`，打开 [http://127.0.0.1:8010](http://127.0.0.1:8010)。预览默认关闭桌面控制，数据单独存放。正式接管旧数据前请阅读[迁移说明](doc/node.md)。

macOS 需要[登录自启](doc/getting-started.md#macos-登录自启)时，从源码目录运行 `npm run deploy:macos`。部署后直接访问本机网页，用 `npm run service:status` 查看服务状态。

启动器会启用本机桌面控制和 Bash。在[本地 Web UI](http://127.0.0.1:8000/) 打开「设置 → 模型供应商」。可添加兼容 Chat Completions 的 API 供应商，也可点击 **Continue with ChatGPT**，授权后选模型并点击「启用套餐」。通过 [mini-harness model list](doc/usage.md#全局默认模型) 查看候选，用 `npx mini-harness model set 2` 切换全局默认。个人套餐支持本机网页、本机 CLI 和[已绑定本人身份的飞书私聊](doc/feishu.md#在飞书切换-chatgpt-套餐)。定时任务和对外接口使用 API 配置。参见[两种接口和计费方式的区别](doc/chat-completions-vs-responses.md)。

其他平台的启动步骤、浏览器依赖和 macOS 桌面权限都在部署指南里。 [安装与部署](doc/getting-started.md)

## 运行流程

```mermaid
%%{init: {"flowchart": {"rankSpacing": 30, "nodeSpacing": 24, "padding": 10}}}%%
flowchart TD
    accTitle: Mini Harness 任务运行流程
    accDescr: Agent 接收任务，通过 Bash 工具调度 Worker，根据返回的观察结果继续执行或交付。
    Entry["Web UI · CLI · 飞书"] <-->|任务 / 回复| Agent["Agent Loop"]
    Agent -->|调用| Bash["Bash 工具"]
    Bash -->|审批后调度| Worker["Worker<br/>桌面 / Chromium"]
    Worker -.->|输出 / 截图| Agent

    classDef entry fill:#f5f3ff,stroke:#a89ae9,color:#30246a
    classDef agent fill:#5441c5,stroke:#4431aa,color:#ffffff
    classDef worker fill:#e9fbf4,stroke:#60b69a,color:#175642
    class Entry,Bash entry
    class Agent agent
    class Worker worker
```

Agent 用 `harness browser` 操作网页，用 `harness computer` 操作本机桌面。浏览器与 Bash 共用任务工作区，Web 页面可以查看 Agent 打开的内置浏览器。Agent 可通过 `harness view` 检查产物，通过 `harness register` 交付文件。上下文超出模型窗口时自动压缩历史记录并继续任务，也可用 `harness compact` 主动触发。

在对话中说明时间和任务，即可创建定时任务。计划也可以从侧栏和 `mini-harness schedule` 管理。 [定时任务使用说明](doc/usage.md#定时任务)

## 记忆管理

Mini Harness 可以跨会话记住你的偏好，帮你接着上次的进度工作。比如，告诉 Agent **「记住，以后先给结论」**，它在新对话中也能按这个偏好回答。

记忆默认关闭。在 **设置 → 记忆** 中启用记忆和个人跨会话记忆。网页和 CLI 共用一份用户画像，飞书按应用和发送者分别保存。

Markdown 文档记录助手风格和用户画像，SQLite 保存并检索相关记忆，Dream 每天合并重复项、标记冲突。点击 **管理文档** 即可编辑文档或恢复历史版本。

![记忆读写流程。Agent 从 Markdown 和 SQLite 获取回答所需的上下文，将新记忆保存到 SQLite，并按设置更新个人文档与日记。](doc/assets/memory-flow.svg)

[查看记忆管理流程与配置说明](doc/skills-and-memory.md#记忆管理流程)

## 文档

| 主题 | 内容 |
| --- | --- |
| [安装与部署](doc/getting-started.md) | 桌面版、无桌面模式、Docker 与模型配置 |
| [使用指南](doc/usage.md) | Web UI、命令行、任务审批、上下文压缩与文件产物 |
| [Worker 指南](doc/workers.md) | 连接桌面、浏览器工作区与 Computer CLI |
| [飞书 IM 接入](doc/feishu.md) | 扫码创建、手动接入、单聊指令与附件 |
| [运行架构](doc/architecture.md) | 单工具架构、模型请求与会话 |
| [Skills 与记忆](doc/skills-and-memory.md) | 技能复用、Markdown 人格和用户画像、记忆设置与管理命令 |
| [API 与端到端验收](doc/api-and-testing.md) | 鉴权、Run 与文件接口、测试环境 |
