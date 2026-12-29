<p align="center">
  <img src="web/logo-light.svg" width="88" height="88" alt="Mini Harness Logo">
</p>
<h1 align="center">Mini Harness</h1>
<p align="center">A lightweight agent runtime with cross-session memory and a single Bash tool for desktop and browser control.</p>
<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>
<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#memory">Memory</a> ·
  <a href="#documentation">Documentation</a>
</p>

## Quick Start

Use Node.js 22.16 or later (24 recommended), npm and Git. This preview runs from source.

> **Before you start** · Local workers run Bash with your user permissions. On macOS and Windows, the launcher also enables desktop control. Keep the service local and use manual approval to review each command. Headless mode still runs Bash.

```bash
git clone https://github.com/weizhouw415/mini-harness.git
cd mini-harness
npm ci
npm start
```

If you already have a checkout, run the last two commands from its root. `npm ci` builds the CLI. For subsequent launches, use `npm start`.

**If an older version is running**, use `npm start -- --preview` for the last step. The preview uses a separate data directory and leaves desktop control off. See the [migration guide](doc/node.md) before switching over.

1. Open the URL printed in your terminal ([default](http://127.0.0.1:8000/) or [preview](http://127.0.0.1:8010/)) and go to **Settings → Model providers** (设置 → 模型供应商).
2. Add a Chat Completions provider or select **Continue with ChatGPT**, authorize access, choose a model and click **启用套餐** (Enable plan).
3. Try asking **“Open example.com and send me a screenshot.”** Review the command and the returned image in the conversation.

A personal ChatGPT plan works in the local Web UI, the local CLI and an [explicitly linked Feishu chat](doc/feishu.md#在飞书切换-chatgpt-套餐). Scheduled tasks and external API calls use the configured API provider. See [model selection](doc/usage.md#全局默认模型) and [how the two APIs differ](doc/chat-completions-vs-responses.md).

[Installation, browser dependencies and desktop permissions](doc/getting-started.md) · [Approval modes](doc/usage.md#审批模式)

## Workflow

![A task goes from the Web UI, CLI or Feishu to the agent. The agent calls Bash and reviews the worker’s output before issuing another command or replying with a file.](doc/assets/workflow.en.svg)

The agent uses `harness browser` for websites and `harness computer` for the local desktop. Browser actions and Bash share a session workspace. You can watch Chromium in the Web UI while the agent works.

The agent can inspect a file with `harness view` and make it available for download with `harness register`. Long conversations are compacted automatically. Use `harness compact` to request an earlier checkpoint.

## Memory

Mini Harness can remember your preferences and pick up where you left off. Tell the agent **“Remember to lead with the conclusion.”** It can apply that preference in your next chat.

Memory is off by default. In **Settings → Memory** (设置 → 记忆), enable memory and personal cross-session memory. The Web UI and CLI share one profile. Feishu keeps a separate profile for each app and sender.

Markdown files define the assistant’s style and your profile. SQLite stores and retrieves relevant memories. The daily Dream job merges duplicates and flags conflicts. Choose **Manage documents** (管理文档) to edit files or restore a previous version.

![Markdown and SQLite supply context for a reply. New memories are saved in SQLite and can update personal documents and journals.](doc/assets/memory-flow.en.svg)

[Read the memory workflow and configuration guide in Chinese](doc/skills-and-memory.md#记忆管理流程).

## Documentation

The detailed guides are in Simplified Chinese.

| Guide | Covers |
| --- | --- |
| [Installation and deployment](doc/getting-started.md) | Desktop and headless setup, Docker, and model configuration |
| [User guide](doc/usage.md) | Web UI, CLI, approvals, context compaction, and artifacts |
| [Workers](doc/workers.md) | Desktop connections, browser workspaces, and the Computer CLI |
| [Feishu IM integration](doc/feishu.md) | QR code and manual setup, direct-message commands, and attachments |
| [Architecture](doc/architecture.md) | Single-tool design, model requests, and sessions |
| [Skills and memory](doc/skills-and-memory.md) | Reusing skills, Markdown personas and user profiles, memory settings and commands |
| [API and end-to-end testing](doc/api-and-testing.md) | Authentication, run and file endpoints, and test setup |

[MIT License](LICENSE) · [Report a security issue privately](https://github.com/weizhouw415/mini-harness/security/advisories/new) · [Third-party browser libraries](web/third-party.txt)
