<p align="center">
  <img src="web/logo-light.svg" width="88" height="88" alt="Mini Harness 标志">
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

预览版从源码启动。请先安装 Git、Node.js 22.16 或更高版本（推荐 24）和 npm。

> **启动前请注意** · 本机 Worker 以当前用户权限执行 Bash。macOS 和 Windows 默认还会启动桌面控制。请仅在本机使用，想逐条检查命令时选择「完全手动」审批。无桌面模式仍可执行 Bash。

```bash
git clone https://github.com/weizhouw415/mini-harness.git
cd mini-harness
npm ci
npm start
```

已有源码时，在仓库根目录运行最后两行即可。`npm ci` 会自动编译，之后只需运行 `npm start`。

**旧版仍在运行时**，请将最后一行换成 `npm start -- --preview`。预览使用单独的数据目录，默认关闭桌面控制。接管旧数据前请阅读[迁移说明](doc/node.md)。

1. 打开终端显示的地址（[默认页面](http://127.0.0.1:8000/)或[预览页面](http://127.0.0.1:8010/)），进入 **设置 → 模型供应商**。
2. 添加兼容 Chat Completions 的 API 供应商，或点击 **Continue with ChatGPT**，授权后选择模型并点击 **启用套餐**。
3. 试着发送 **「打开 example.com，截张图发给我。」** 在对话中查看执行的命令和返回的截图。

个人 ChatGPT 套餐支持本机网页、本机 CLI 和[已绑定本人身份的飞书私聊](doc/feishu.md#在飞书切换-chatgpt-套餐)。定时任务和外部 API 请求使用 API 供应商。详见[切换默认模型](doc/usage.md#全局默认模型)和[两种接口与计费方式的区别](doc/chat-completions-vs-responses.md)。

[安装、浏览器依赖与桌面权限](doc/getting-started.md) · [macOS 登录自启](doc/getting-started.md#macos-登录自启) · [审批模式](doc/usage.md#审批模式)

## 运行流程

![网页、命令行或飞书将任务交给 Agent。Agent 调用 Bash，按审批规则放行后由 Worker 执行。Agent 根据输出和截图继续操作，或回复并交付文件。](doc/assets/workflow.svg)

Agent 用 `harness browser` 操作网页，用 `harness computer` 操作本机桌面。浏览器与 Bash 共用会话工作区。你可以在网页上实时查看 Agent 打开的 Chromium 页面。

Agent 可以用 `harness view` 检查文件，用 `harness register` 交付文件。长对话会自动压缩历史记录，也可以用 `harness compact` 提前触发。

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

[MIT 许可证](LICENSE) · [私密报告安全问题](https://github.com/weizhouw415/mini-harness/security/advisories/new) · [前端第三方依赖与许可](web/third-party.txt)
