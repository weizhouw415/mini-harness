# API 与端到端验收

## API

用 `mini-harness serve` 在本机启动后，直接打开 [本地 Web UI](http://127.0.0.1:8000/)。

免 Token 连接只用于直接访问本机回环地址的浏览器页面，CLI 和外部 API 客户端仍使用 `HARNESS_API_TOKEN`。

FastAPI 接口文档在 `/docs`。除健康检查和 Worker 握手外，请求使用 `Authorization: Bearer <HARNESS_API_TOKEN>`。核心入口是 `POST /v1/runs`、`GET /v1/runs/{id}` 和 `GET /v1/runs/{id}/events`。

传入 `"route_by_tool": true` 可按工具选择环境，网页和 CLI 默认使用此模式。旧调用可用 `worker_id` 指定节点，或用 `worker_target` 选择 `desktop`、`browser`、`auto`。旧 `auto` 优先空闲桌面，其次空闲浏览器。`GET /v1/runs/{id}/browser` 返回当前或最终的 JPEG 浏览器画面，暂无画面时返回 `204`。

网页通过 `GET /v1/runs/{id}/browser/stream` 订阅实时画面。此接口返回 SSE 流，每条画面消息携带 Base64 编码的 JPEG，任务结束时发送 `end` 事件。

### 定时任务接口

`GET /v1/schedules` 列出定时任务，`POST /v1/schedules` 创建任务。创建请求包含 `name`、`task` 和 `cron`、`every`、`at`、`in` 其中之一，可选传入 `timezone`、`worker_id`、`approval_mode`、`session_id`、`max_runs` 和 `paused`。`at` 是带 UTC 偏移的 ISO 8601 时间。网页也可以使用 `local_at` 传入无偏移的本地时间，并通过 `timezone` 指定时区。

设置 `delivery_channel` 为 `feishu` 并通过 `delivery_recipient` 指定当前机器人允许名单中的 Open ID，即可将结果投递至飞书单聊。允许名单只有一人时可以省略接收人。通过飞书会话创建的计划默认发送给发起人。`delivery_channel` 为 `web` 时只保存在网页对话中。执行历史包含 `delivery_status`、`delivery_error` 和 `delivered_at`，可用于检查发送、重试或接收人配置状态。

`POST /v1/schedules/preview` 使用相同的时间字段返回未来执行时间。`GET /v1/schedules/{id}` 查看详情，`PATCH /v1/schedules/{id}` 修改配置，`GET /v1/schedules/{id}/history` 查看触发记录。`POST /v1/schedules/{id}/run`、`/pause` 和 `/resume` 分别立即执行、暂停和恢复，`DELETE /v1/schedules/{id}` 删除计划并保留历史。接口使用与其他控制接口一致的认证方式。

API 调用方可在创建 Run 时传入 `"approval_mode": "auto"`，省略时沿用旧审批行为。未结束的网页 Run 可以用 `PATCH /v1/runs/{id}/approval-mode` 更改审批模式。`POST /v1/runs/{id}/compact` 为未结束的 Run 调度上下文压缩，返回 `202`，在下一个模型步骤前生效；已结束的 Run 返回 `409`。`POST /v1/chat/completions` 提供非流式文本请求，长任务可通过返回的 Run ID 从核心接口继续查看。服务进程使用单个 Uvicorn 实例。

启用记忆后，`GET /v1/memory/history/recent?session_id=SESSION_ID` 列出近期 Run，`GET /v1/memory/history/search?session_id=SESSION_ID&q=关键词` 检索历史；`GET /v1/memory/history/RUN_ID?session_id=SESSION_ID&q=关键词` 查看 Run 及聚焦片段。`GET /v1/memory/history/RUN_ID/events/SEQ?session_id=SESSION_ID&offset=0` 分页查看事件，`GET /v1/memory/history/RUN_ID/fields/task` 和 `/fields/output` 以同样方式读取任务和最终回复。历史范围遵循[记忆设置](skills-and-memory.md#查找历史会话)。

### 文件上传与下载

API 客户端可向 `POST /v1/uploads` 发送 `application/octet-stream` 原始文件，在 `X-File-Name` 中提供 URL 编码后的文件名，并将返回的 ID 作为 `upload_ids` 传给 `POST /v1/runs`。运行的文件列表和下载地址分别为 `GET /v1/runs/{id}/files` 和 `GET /v1/runs/{id}/files/{file_id}`。

## 运行测试

按[无桌面安装步骤](getting-started.md#linux-无桌面模式)安装 `[cloud,test]` 依赖并准备 Chromium。在已激活虚拟环境的终端运行 `python -m pytest`。

端到端验收使用本地测试网站和确定性测试模型，通过真实 WebSocket 与 Chromium 登录、下载 CSV、用 Bash 转换、再上传结果。它不需要真实账号或模型 API 密钥。设置 `MINI_CLOUD_BROWSER_EXECUTABLE` 可使用已有 Chromium。
