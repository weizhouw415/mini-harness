# 使用指南

## 网页对话

侧栏按「网页对话」和「飞书对话」分别显示最多 100 个近期会话及其运行状态，通过 CLI 创建的会话列在「网页对话」中。点击「新建对话」会创建网页会话。网页会话在当前轮结束后可继续发送消息。
助手回复支持 Markdown。每轮可展开运行轨迹和截图，也可以审批、恢复或取消当前运行。Enter 发送，Shift+Enter 换行。

Agent 根据任务选用命令。打开网站、填表或下载文件时用 `harness browser`，操作本机应用和系统界面时用 `harness computer`。同一轮可以使用两种操作。审批卡和运行轨迹会显示实际的操作目标。

点击对话右上方的「任务工作区」，上方是当前 Run 的实时浏览器，下方是对话产物。宽屏下，Agent 首次操作浏览器时会自动打开工作区。关闭工作区会断开画面流。每个 Run 使用独立的 Chromium 会话，浏览器操作在后台完成，不占用本机屏幕、键盘或鼠标。

## 命令行

在已安装 Mini Harness 的终端中设置 `HARNESS_API_TOKEN`。本地启动时可从 `~/.mini-harness/data/local.env` 读取该值，Compose 部署使用 `compose.env` 中的同名变量。如果服务使用其他地址或端口，同时设置 `HARNESS_URL`。

```bash
mini-harness workers
mini-harness run '打开 https://example.com，截图并告诉我页面标题。' --wait
mini-harness browser RUN_ID --output browser.jpg
mini-harness trace RUN_ID
mini-harness compact RUN_ID
```

CLI 默认与网页一样按操作自动选择环境。需要固定到指定节点时仍可使用 `--worker WORKER_ID`，用 `--session SESSION_ID` 可以延续会话。同一会话跨轮保留工作区文件，首次使用后绑定原 Worker；所需 Worker 忙碌或离线时任务会暂停，待环境可用后可用 `mini-harness resume RUN_ID` 继续。Worker 重启后工作区文件仍保留，但原 Run 的活动状态可能无法恢复；可取消原 Run 并在同一会话中继续。若工作区目录被删除或存储丢失，系统不会悄悄创建空目录冒充原工作区。断线发生在操作发出之后时，轨迹会记录结果未知，Agent 可以先观察再决定下一步。用 `mini-harness cancel RUN_ID` 取消并释放节点。

`mini-harness run` 默认使用自动审批，可用 `--approval-mode manual` 或 `--approval-mode allow` 切换模式。`--wait` 遇到待审批操作时会返回 Run ID 和操作详情。用 `mini-harness approve RUN_ID CALL_ID allow` 放行，或用 `deny` 拒绝。通过 `mini-harness status RUN_ID` 查看后续状态。

## 审批模式

输入框下方的审批模式可以在运行中切换。已经开始的工具操作会继续执行，正在等待审批和还未执行的操作按新模式判断。没有运行中的任务时，所选模式用于下一条消息。

- **完全手动**需要确认每次工具调用。
- **自动审批**直接放行日常终端命令和 Worker 支持的界面操作。识别到 `rm -rf`、磁盘格式化等高风险命令时等待确认。运行轨迹会记录审批理由。规则检查提交的命令，脚本内部的行为仍由 Worker 权限限制。
- **完全允许**直接执行工具调用。Worker 自己的权限限制继续生效。

## 上下文压缩

模型上下文有限，长任务或延续旧会话时提示词可能超出模型窗口。Mini Harness 会自动压缩上下文并继续任务，而不是直接失败：

- 会话历史超过上下文预算（`HARNESS_CONTEXT_CHARS`，默认 48000 字符）时，较早的 Run 会被摘要为压缩记录，当前 Run 的已完成步骤生成工作检查点。
- 模型服务返回上下文超限错误时自动重试：先摘要历史，仍超限则进一步截断大型工具结果和图片预览，最多两次。原始运行记录始终保留，可在运行轨迹中查看。
- 摘要持久保存，同一会话的后续 Run 直接复用，不会重复请求模型。

也可以主动触发压缩：模型在 Bash 中执行单独的 `harness compact`，或在终端运行 `mini-harness compact RUN_ID`（对应 `POST /v1/runs/RUN_ID/compact`）。压缩在下一个模型步骤前生效，运行轨迹会显示「上下文已压缩」。已结束的任务不能压缩；失败后延续会话时，新 Run 会自动压缩旧历史。

## 上传附件与查看产物

通过输入框旁的附件按钮选择文件。每轮可上传 8 个文件，单个文件最多 20 MiB，合计最多 40 MiB。原件保存在服务端，浏览器和 Bash 工作区就绪后会收到 `uploads/` 目录中的副本。模型会收到原件路径，并在前几步收到支持格式的图像预览或文本摘要。

Agent 可以通过 Bash 执行 `harness view`，主动查看工作区内的文件。例如执行 `harness view page.html` 直接检查网页的实际渲染效果，或用 Playwright 生成 `preview.png` 再执行 `harness view preview.png`。`harness view --help` 列出页面、工作表、视频帧和图像裁剪等选项。用 `harness register <文件路径>` 将原件交付给用户。两条命令在 Bash 调用结束时读取文件，并沿用现有的 Bash 审批模式。

右侧工作区的「产物」按对话轮次列出交付文件和运行预览。点击产物、附件或轨迹截图可在同一工作区预览图片或文本并下载原件。产物默认显示同一路径的最新版本，可在详情里切换历史版本。已登记文件随服务数据目录保留。PDF 预览需要 Poppler，SVG 渲染需要 `rsvg-convert`，Word 和 PowerPoint 的页面渲染需要在 Worker 上安装 LibreOffice，媒体预览需要 FFmpeg。HTML 预览用内置的 Playwright Chromium 离线渲染（不加载网络或本地外部资源），未安装浏览器时回退为源码文本。模型视觉预览需要支持图像输入的 OpenAI 兼容模型。

如果模型服务明确返回不支持图片输入，当前任务会自动停止向模型发送图片，并向模型说明视觉预览不可用；原文件和文字结果仍然保留，任务继续执行。需要视觉检查时，应改用支持图片输入的模型。

## 任务能力

在「设置 → 任务能力」中可以分别启用或关闭文件预览（`view`）、文件交付（`register`）和界面操作（`computer_use`）。默认均启用，Bash 始终可用。全部关闭时，模型仅通过 Bash 执行任务。设置保存在 `HARNESS_DATA_DIR/capabilities.json`。每个任务开始时固定一份配置，暂停恢复时沿用。关闭能力时，需同时更新独立运行的 Worker 到支持能力开关的版本。
