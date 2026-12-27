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

### 全局默认模型

在本机运行以下命令。若尚未激活项目虚拟环境，可在项目根目录把命令开头的 `mini-harness` 换成 `.venv/bin/mini-harness`。

```bash
mini-harness model                   # 当前默认模型
mini-harness model list              # 可用模型，星号标记当前选项
mini-harness model set 2             # 按列表编号切换，等同于 mini-harness model 2
mini-harness model set '供应商/模型名'  # 重名时可用完整名称或编号
mini-harness model set chatgpt       # 已授权的个人套餐
mini-harness model default           # 切回最近的全局 API 默认模型
mini-harness model list --json       # 供脚本读取
```

`model` 直接更新运行中服务的配置，重启后仍保留。默认本机地址 `http://127.0.0.1:8000` 上，若未设置 `HARNESS_API_TOKEN`，此命令可使用本机 `local.env` 中的令牌。其他本机端口需显式提供令牌。远程地址不提供模型管理。`run` 等其他命令仍按前文配置令牌。

- **API 模型**会成为该供应商的默认模型，并将该供应商设为全局默认。跟随默认的网页、CLI、飞书、定时任务和外部 API 都会使用它。正在运行的 API 任务也可能从下一次请求开始使用新模型。已在飞书用 `/model` 单独选择的会话保持原选择。
- **ChatGPT 套餐**需要先在网页登录。选择后，本机网页和本机 `mini-harness run` 的新任务使用套餐。`chatgpt` 选取该账号当前模型，未选过时使用账号列表首个可用模型。多账号时用编号，也可用唯一的 `ChatGPT/模型名`。套餐失效或超额时需手动处理。
- **飞书私聊**要先[绑定本人账号](feishu.md#在飞书切换-chatgpt-套餐)，再发 `/model chatgpt`。飞书的 `/model default` 和 `/new` 跟随全局 API 默认。定时任务、远程客户端和外部 `/v1` 接口继续走 API 配置。

## 审批模式

输入框下方的审批模式可以在运行中切换。已经开始的工具操作会继续执行，正在等待审批和还未执行的操作按新模式判断。没有运行中的任务时，所选模式用于下一条消息。

- **完全手动**需要确认每次工具调用。
- **自动审批**直接放行日常终端命令和 Worker 支持的界面操作。识别到 `rm -rf`、磁盘格式化等高风险命令时等待确认。运行轨迹会记录审批理由。规则检查提交的命令，脚本内部的行为仍由 Worker 权限限制。
- **完全允许**直接执行工具调用。Worker 自己的权限限制继续生效。

## 定时任务

可以在对话中提出定时要求，例如「每天早上 9 点整理 AI 新闻」或「30 分钟后检查构建状态」。Agent 会通过 `harness schedule` 创建任务。在自动审批和完全允许模式下，所有 `harness schedule` 命令（创建、查询、修改、暂停、恢复、删除和立即执行）都会直接执行；完全手动模式下变更操作需要确认。创建成功后会返回任务 ID、时区和下次执行时间。每个任务默认使用独立对话，执行结果、轨迹和产物都保存在该对话中。

此前因旧规则而等待确认的定时任务操作，会在服务重启后按新的审批规则继续处理。完全手动模式下的操作仍会等待确认。

在侧栏点击「定时任务」，可以创建、编辑、暂停、恢复和删除计划，也可以预览执行时间、立即执行或查看历史。手动执行不会改变定时计划或计入最多定时执行次数。删除计划会保留已生成的对话和运行记录。

在飞书单聊中创建的计划默认将结果发送给发起人。在网页创建或编辑计划时，可以将「结果发送到」设为「飞书单聊」，并从飞书设置的允许名单中选择接收人。每次运行的最终回复、等待审批提示和已登记的输出文件会发送到所选单聊，运行轨迹仍保存在网页中。

终端使用同样的命令管理计划。先按[命令行](#命令行)设置 `HARNESS_API_TOKEN`。

```bash
mini-harness schedule create --name '工作日报' --cron '0 9 * * 1-5' --timezone Asia/Shanghai --task '整理今天的工作日报'
mini-harness schedule create --name '服务巡检' --every 30m --task '检查服务状态'
mini-harness schedule create --name '稍后检查' --in 30m --task '检查构建是否完成'
mini-harness schedule create --name '月末总结' --at '2026-12-31T18:00:00+08:00' --task '整理月度总结'
mini-harness schedule create --name '飞书日报' --cron '0 9 * * *' --task '整理日报' --delivery feishu --recipient ou_example123
mini-harness schedule list
mini-harness schedule get SCHEDULE_ID
mini-harness schedule update SCHEDULE_ID --cron '0 8 * * 1-5'
mini-harness schedule run SCHEDULE_ID
mini-harness schedule history SCHEDULE_ID
mini-harness schedule pause SCHEDULE_ID
mini-harness schedule resume SCHEDULE_ID
mini-harness schedule delete SCHEDULE_ID
```

`--cron`、`--every`、`--at`、`--in` 四选一。Cron 使用分钟、小时、日、月、星期五个字段。间隔支持 `s`、`m`、`h`、`d`、`w`，循环任务最短间隔为 1 分钟。`--at` 需要 ISO 8601 时间及 UTC 偏移。默认时区是 `Asia/Shanghai`，可通过 `--timezone` 指定 IANA 时区。周期任务遇到夏令时跳过的本地时间时不会执行，时钟回拨时出现两次的时间会执行两次。网页创建一次性任务时，若所选本地时间出现两次，使用第一次。其他参数可通过 `mini-harness schedule create --help` 查看。

到达时间后，服务会创建普通 Run 并按计划的审批模式执行。默认使用自动审批，Worker 离线、高风险操作待审批等情况沿用现有运行机制。若前一次 Run 仍在排队、运行、暂停或等待审批，本次会跳过并记录原因。暂停计划只影响后续触发，已创建的 Run 继续执行。

定时器随 Harness Server 运行。服务停止、电脑休眠或进程退出期间无法准时触发，恢复后周期计划最多补执行最近一次，一次性计划可在计划时间后的 24 小时内补执行，超过后标记为过期。服务重启时已开始或排队的 Run 会按照现有机制暂停，需要手动恢复。macOS 本地版可在「设置 → 后台运行」中启用防止空闲休眠。

飞书接收人需要在当前机器人的允许名单和应用可用范围内，上例中的 `ou_example123` 需替换为实际 Open ID。名单中只有一人时，终端可以省略 `--recipient`。如果飞书连接停用或发送失败，投递记录会保留并在连接或权限恢复后重试。网页的定时任务列表和执行记录会显示发送状态。更改接收人只影响之后创建的 Run，之前等待发送的结果仍绑定原接收人。

原有由飞书单聊创建的计划会在升级后默认发送后续结果，历史 Run 不会补发。计划支持飞书单聊，暂不支持群聊投递。Agent 不能将计划的审批模式设置为完全允许。计划生成的 Run 不能再创建或触发其他计划。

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
