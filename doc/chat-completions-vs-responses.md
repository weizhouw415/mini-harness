# Chat Completions 和 Responses API 有什么区别？

**Mini Harness 使用与开发指南 · 2026-12-27**

如果你只想用自己的 ChatGPT 套餐，在本机打开「设置 → 模型供应商 → ChatGPT 套餐」，点击 **Continue with ChatGPT**。在 OpenAI 页面确认套餐授权，回到 Mini Harness 选择模型，点击「启用套餐」。输入框附近出现「正在使用 ChatGPT 套餐」后再发送任务。「测试（消耗额度）」会真实请求一次模型，可以跳过。

## 先分清三个选择

**模型**决定能力，**接口**决定程序怎样交谈，**授权**决定能调用什么以及用哪份额度。相同的模型可以通过不同接口提供，同一接口也能接受不同类型的授权。

| 你想做什么 | Mini Harness 中的选择 | 发给上游的请求 | 使用哪份额度 |
| --- | --- | --- | --- |
| 本机自己用 ChatGPT 套餐 | ChatGPT 套餐 → 登录并启用 | OpenAI Responses + SIWC 授权 | 该账号获准共享的套餐用量或积分，受应用上限约束 |
| 沿用现有模型网关或供应商 | 添加 API 供应商 → 填写 Base URL、模型及所需密钥 | 供应商的 Chat Completions 兼容接口 | 由供应商或网关结算 |
| 在另一个程序里用 OpenAI API Key 调 Responses | 当前 Mini Harness 没有为此新增入口 | OpenAI Responses + API Key | OpenAI API 项目的计费账户 |

只把 URL 从 `/chat/completions` 改成 `/responses`，旧请求体和解析代码仍然不兼容，原 API Key 也仍走 API 账单。ChatGPT 套餐授权需要用户主动同意，并且令牌具有 `chatgpt.tokens.use.direct` 权限。单纯登录成功只说明身份通过验证。详见 [OpenAI 的账单说明](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)和 [SIWC 授权流程](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)。

## 两套协议怎么读

用一个任务来理解。你说「执行 `pwd`，告诉我工作目录」。模型先请求调用 Bash，Mini Harness 审批、执行，拿到路径后再请模型回答。**两种接口都能完成这件事**，差异在于怎样表达中间步骤。

| 环节 | Chat Completions | Responses |
| --- | --- | --- |
| 发请求 | `POST /v1/chat/completions` | `POST /v1/responses` |
| 组织上下文 | `messages[]` 按角色放消息 | `input` 接受文本或一组条目。消息、函数调用、执行结果可以各占一项 |
| 放应用指令 | 按模型支持使用 `system` 或 `developer` 消息 | `instructions` 或 `developer` 消息。当前套餐路径使用后者 |
| 读最终文本 | 非流式常看 `choices[0].message.content` | 遍历 `output[]` 中的消息和 `output_text` 内容。支持的 SDK 提供 `response.output_text` 便捷属性 |
| 读流式文本 | `choices[0].delta.content` | `response.output_text.delta` 事件的 `delta` |
| 声明函数 | 描述、参数在 `tools[].function` 内 | 函数定义的字段直接放在函数项上。套餐路径再按命名空间分组 |
| 匹配工具结果 | `tool_calls[].id` 对应 `tool_call_id` | `function_call.call_id` 对应 `function_call_output.call_id` |
| 结构化输出 | `response_format` | `text.format`。具体功能受模型和授权限制 |
| 多轮状态 | 客户端通常重发所需消息 | 普通 API 可手动带历史、用 `previous_response_id` 或 Conversations。本文的 SIWC HTTP 请求手动带历史 |
| 用量字段 | `prompt_tokens`、`completion_tokens` | `input_tokens`、`output_tokens`。Mini Harness 映射为已有统计字段 |

Responses 中 `output[0]` 可能是推理条目或工具调用。假定第一个元素总有文本会漏掉回答。OpenAI 推荐新项目使用 Responses，仍然支持 Chat Completions。需要对接多家兼容网关时，保留 Chat Completions 的价值很直接。参考[迁移指南](https://developers.openai.com/api/docs/guides/migrate-to-responses)和[函数调用指南](https://developers.openai.com/api/docs/guides/function-calling)。

## 一次 Bash 调用，逐步对照

以下是简化后的 HTTP 请求体。模型名是占位符，工具只保留必填字段。为了聚焦协议，省略系统长提示、时间提示和鉴权头。`/workspace/demo` 是示例目录。

### 第一步 · 把任务和工具发给模型

**Chat Completions**

```json
{
  "model": "<供应商模型名>",
  "stream": true,
  "stream_options": {"include_usage": true},
  "messages": [
    {"role": "system", "content": "按工具的真实结果回答。"},
    {"role": "user", "content": "执行 pwd，告诉我工作目录。"}
  ],
  "tools": [{
    "type": "function",
    "function": {
      "name": "bash",
      "description": "在当前工作区运行命令。",
      "parameters": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": false
      }
    }
  }]
}
```

**Responses，采用本次 SIWC 的 HTTP 约束**

```json
{
  "model": "<账号模型列表返回的 slug>",
  "stream": true,
  "store": false,
  "include": ["reasoning.encrypted_content"],
  "input": [
    {"role": "developer", "content": "按工具的真实结果回答。"},
    {"role": "user", "content": "执行 pwd，告诉我工作目录。"}
  ],
  "tools": [{
    "type": "namespace",
    "name": "mini_harness",
    "description": "Mini Harness 本机工具。",
    "tools": [{
      "type": "function",
      "name": "bash",
      "description": "在当前工作区运行命令。",
      "strict": false,
      "parameters": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": false
      }
    }]
  }]
}
```

普通 Responses 也可以直接放函数定义。这里多包一层 `namespace` 来符合当前套餐路径的要求。Mini Harness 的完整 Bash 定义有可选的超时等参数，因此显式使用 `strict: false`，执行前仍按程序规则校验参数和审批。模型只提出调用，真正执行命令的是 Worker。

### 第二步 · 收到调用、执行、送回结果

假设模型给这次调用分配了 `call_7`，Bash 返回 `/workspace/demo`。保留第一步的上下文和工具声明，将下面两项追加进各自的数组，再发起第二次请求。

**追加到 Chat Completions 的 `messages`**

```json
[
  {
    "role": "assistant",
    "content": null,
    "tool_calls": [{
      "id": "call_7",
      "type": "function",
      "function": {"name": "bash", "arguments": "{\"command\":\"pwd\"}"}
    }]
  },
  {"role": "tool", "tool_call_id": "call_7", "content": "/workspace/demo"}
]
```

**追加到 Responses 的 `input`**

```json
[
  {
    "type": "function_call",
    "namespace": "mini_harness",
    "name": "bash",
    "call_id": "call_7",
    "arguments": "{\"command\":\"pwd\"}"
  },
  {"type": "function_call_output", "call_id": "call_7", "output": "/workspace/demo"}
]
```

最容易接错的是 `id`。Responses 可能同时给出 `id: fc_123` 和 `call_id: call_7`。前者标识输出条目，后者把工具结果和调用配对。一次请求有多个工具时，每个结果都要保留自己的 `call_id`。若推理模型还返回了需要回传的推理条目，也需按顺序带回。本实现只在当前运行的模型实例内暂存加密推理条目，模型实例重建时依据已记录的消息和工具结果重建上下文。参见[推理模型指南](https://developers.openai.com/api/docs/guides/reasoning)。

### 第三步 · 流式显示最终回答

- **Chat Completions** 逐块拼接 `delta.content`。工具参数也可能分成多块，按调用索引拼接，结合 `finish_reason` 和流结束标志判断是否完整。
- **Responses** 按事件类型处理。`response.output_text.delta` 用于即时显示，`response.output_item.done` 说明单个条目已结束。Mini Harness 等到 `response.completed` 才接受本轮结果。遇到 `response.failed`、`response.incomplete` 或提前断开，不执行该轮未确认的命令。

最终你看到的回答可以完全相同，例如「当前工作目录是 `/workspace/demo`」。工具调用和结果回传通常涉及两次推理，复杂任务可能有更多轮。参见[流式事件说明](https://developers.openai.com/api/docs/guides/streaming-responses)。

## 为什么套餐模式需要单独实现

| 关心的问题 | 本次 Mini Harness 的处理 |
| --- | --- |
| 能否直接填一个模型名 | 从当前账号的 `GET /v1/models` 读取可见模型，显示 `display_name`，请求时发送 `slug`。账号和工作空间可用范围可能不同 |
| 能否用服务端接续对话 | 套餐 HTTP 入口要求 `store: false`、`stream: true` 和数组形式的 `input`，不使用 `previous_response_id` 或 `conversation`。Mini Harness 从本机记录构建上下文 |
| 模型能看哪些内容 | 任务所需的历史、记忆、附件预览、图片和工具输出可能随请求发送给 OpenAI。`store: false` 不会删除本机历史，也不等于所有环节零留存 |
| 能否继续用 Bash | 沿用 Mini Harness 审批和 Worker。本地工具与 OpenAI 托管工具分开。套餐路径当前对文件搜索、代码解释器、图像生成等托管功能有限制 |
| 用量不够怎么办 | 看到限额提示后先到 [ChatGPT 用量设置](https://chatgpt.com/settings/usage)核对应用上限和套餐用量。处理后可点击「恢复请求」，也可手动启用 API 供应商。系统不会自动换账号或改走 API Key |
| 哪些任务会用个人额度 | 启用套餐后的本机网页与本机 CLI 新任务、[本人绑定的飞书私聊](feishu.md#在飞书切换-chatgpt-套餐)中显式切换到套餐的任务，以及相关工具回合、必要的上下文压缩和主动模型测试。任务创建时固定套餐账号和模型 |
| 哪些任务仍走原配置 | 远端 CLI、未选套餐的飞书会话、定时任务、外部 `/v1/runs` 和 `/v1/chat/completions` 使用原 API 配置。套餐任务不自动触发事后记忆提取、技能复盘或后台命令完成后的模型唤醒。后台结果可在任务面板查看 |

普通 Responses API 使用 `previous_response_id` 可减少客户端管理历史的代码，历史输入仍可能计入 API 输入用量。套餐剩余量、应用上限和 API 账单应各自查看。模型返回的 token 统计无法直接换算成套餐剩余百分比。

配置时请区分两个方向。外部程序向 Mini Harness 调用的 `/v1/chat/completions` 是它对外提供的接口。Mini Harness 向 OpenAI 发送的 `/v1/responses` 是此次新增的上游调用。两者的授权和用途独立。个人套餐只服务本人操作的 Mini Harness，不对其他程序提供通用转发。

相关官方说明包括 [SIWC 模型与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)、[套餐接入限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)、[会话状态与计费](https://developers.openai.com/api/docs/guides/conversation-state)、[API 数据控制](https://developers.openai.com/api/docs/guides/your-data)和 [SIWC 使用条款](https://openai.com/policies/sign-in-with-chatgpt-terms/)。

## 代码索引

- [登录、刷新和撤销](../harness/siwc.py)与[本机配置接口](../harness/api/chatgpt.py)
- [Responses 请求与事件解析](../harness/core/responses.py)和[原有 Chat Completions 实现](../harness/core/llm.py)
- [任务选择与工具执行](../harness/core/agent.py)、[模型设置面板](../harness/api/web/chatgpt.js)与[模拟集成测试](../tests/test_siwc.py)
