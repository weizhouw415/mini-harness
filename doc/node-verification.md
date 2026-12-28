# Node 版迁移验收清单

旧实现和用例保留在 `harness/`、`tests/`。下表列出新版可重复的验收场景。每项的覆盖范围以测试代码为准，仍需在目标账号或设备上验证的部分单列在后面。

## 可重复测试

在仓库根目录运行 `npm run check`、`npm run test:all` 和 `npm run test:pack`。前两项使用已安装的依赖，打包测试需要 npm 缓存或网络。常规测试在临时目录创建数据，在回环端口运行独立服务。飞书测试只替换 SDK 的网络请求，模型响应使用固定样本。

| 功能 | 验收场景 | 测试文件 |
| --- | --- | --- |
| 旧数据和启动 | 旧表迁移前备份、令牌复用、端口占用、重复启动保护、重启后保留待审批操作 | [runtime](../test/runtime.test.mjs) |
| 网页对话 | 真实 Chromium 发消息、流式事件、会话和工作区复用、取消、审批和拒绝 | [runtime](../test/runtime.test.mjs) |
| ChatGPT 与 API 模型 | 无响应类型、错误类型、跨字节分包、断流、普通 JSON、工具参数拼接、用量、限额、重试上限、模型切换和连接测试 | [integrations](../test/integrations.test.mjs) 和 [runtime](../test/runtime.test.mjs) |
| 飞书消息 | 收件去重、排队回应、结束移除表情、阶段说明、工具卡片更新、Markdown 嵌套代码、长回复、附件、重连、发送失败重试 | [feishu](../test/feishu.test.mjs) |
| 飞书指令与审批 | 新会话、停止、模型选择、个人绑定隔离、审批码、长命令分卡、回传参数和审批人校验 | [feishu](../test/feishu.test.mjs) |
| 附件与浏览器 | 原件留存和隔离、预览、图片裁切、表格选页、文件登记下载、浏览器导航、填表及画面、离线视频、macOS 多页 PDF | [integrations](../test/integrations.test.mjs) 和 [runtime](../test/runtime.test.mjs) |
| 长任务 | 手动压缩、执行检查点、重启复用、上下文超限恢复、纯文本模型兼容、已完成工具不重放 | [integrations](../test/integrations.test.mjs) 和 [runtime](../test/runtime.test.mjs) |
| 定时与后台任务 | 时区、创建编辑、暂停恢复、立即执行、执行历史、飞书暂停和重试、后台唤醒、日志与停止 | [runtime](../test/runtime.test.mjs) 和 [feishu](../test/feishu.test.mjs) |
| 记忆和技能 | 记忆范围、提取、召回、遗忘、历史脱敏、文档编辑与版本、纠正后技能复盘、新增与更新备份 | [runtime](../test/runtime.test.mjs) |
| 部署包 | 在空目录安装打包产物，用 npx 验证网页、CLI、API、三个浏览器 Worker 和正常退出 | [pack](../test/pack.mjs) |

## 目标环境验收

- 在 macOS 上运行 `npm run service:status`。确认本地页面、Worker 列表和飞书连接。桌面 Worker 的 `capabilities.permissions` 提供键鼠和录屏权限预检。实际控制、前台窗口和共享 Chrome 标签页仍需在获准的测试环境操作。
- 在网页的模型设置中测试当前账号，并用新会话检查回复。旧任务保留原来的结果，升级不会自动重跑。登录回调、切换账号、套餐限额和第三方 API 的实际行为取决于账号状态。
- 在获准的飞书机器人单聊中发送「请先说明步骤，执行一次 printf OK，最后用 Markdown 标题、表格和一个 Bash 代码块总结」。检查原消息表情、阶段说明、执行卡片、最终卡片和表情移除。纯聊天不会产生工具进度。再通过测试附件、审批按钮及定时消息验收相应权限。连接成功只证明长连接已建立。
- 按目标部署方式另行检查 Windows、Docker、远程 Worker、外部向量服务和长期记忆整理。Office 版式渲染依赖 LibreOffice，缺失时使用文本预览。部分视频编码仍需要 FFmpeg。
