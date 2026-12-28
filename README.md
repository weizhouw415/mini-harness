<p align="center">
  <img src="harness/api/web/logo-light.svg" width="88" height="88" alt="Mini Harness Logo">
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

This preview uses Node.js 22.16+ (24 recommended) and TypeScript. Run these commands from the repository root.

```bash
npm ci
npx mini-harness
```

The install step builds the CLI. Subsequent launches need only the second command. The server, workers and npm package run without Python. This preview has not been published to the public registry.

**If an older instance is running**, use `npx mini-harness --preview` to start an isolated headless instance on port 8010. See the [migration guide in Chinese](doc/node.md) for running an isolated preview and switching over safely.

The launcher enables local desktop control and Bash. In the [local Web UI](http://127.0.0.1:8000/), open Settings → Model providers (设置 → 模型供应商). Add a Chat Completions provider or choose **Continue with ChatGPT**, authorize plan usage, pick a model and click 启用套餐. Use [mini-harness model list](doc/usage.md#全局默认模型) to view models and `npx mini-harness model set 2` to switch the global default. Personal plan usage is available for the local UI, local CLI and an [explicitly linked personal Feishu chat](doc/feishu.md#在飞书切换-chatgpt-套餐). Schedules and external API clients keep the API provider. See the [protocol comparison in Chinese](doc/chat-completions-vs-responses.md).

The setup guide covers browser dependencies, macOS permissions, and setup on Windows, Linux, and Docker. [Installation and deployment](doc/getting-started.md)

## Workflow

```mermaid
%%{init: {"flowchart": {"rankSpacing": 30, "nodeSpacing": 24, "padding": 10}}}%%
flowchart TD
    accTitle: Mini Harness task workflow
    accDescr: The agent sends Bash tool calls to a worker and uses the results to continue or deliver its response.
    Entry["Web UI · CLI · Feishu"] <-->|Task / response| Agent["Agent Loop"]
    Agent -->|Tool call| Bash["Bash tool"]
    Bash -->|Approval and dispatch| Worker["Worker<br/>Desktop / Chromium"]
    Worker -.->|Output / screenshots| Agent

    classDef entry fill:#f5f3ff,stroke:#a89ae9,color:#30246a
    classDef agent fill:#5441c5,stroke:#4431aa,color:#ffffff
    classDef worker fill:#e9fbf4,stroke:#60b69a,color:#175642
    class Entry,Bash entry
    class Agent agent
    class Worker worker
```

The agent uses `harness browser` for websites and `harness computer` for the local desktop. Browser actions and Bash share the run's workspace. The web UI can display the private Chromium page while the agent works. Use `harness view` to inspect artifacts and `harness register` to deliver files. When the context outgrows the model window, earlier history is compacted automatically and the task continues; `harness compact` triggers it manually.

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
