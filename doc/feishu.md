# 飞书 IM 接入

飞书依赖随 Mini Harness 一起安装，Docker 服务端镜像也会包含这些依赖。旧版本地环境运行 `mini-harness local` 时会自动补装缺失的飞书依赖。飞书只需要服务端能够访问飞书开放平台，无需公开本地 API。

## 扫码创建与补授权

在「设置 → 飞书 IM」点击「生成二维码」，用手机飞书扫一扫并确认创建。Mini Harness 会自动保存机器人凭证、启用连接，并仅将扫码账号加入允许名单。确认后，在手机飞书打开机器人并发送单聊消息。如企业要求审批，按飞书页面提示完成审批后再测试消息。已有机器人可以展开「手动配置已有机器人」。 [飞书官方扫码注册说明](https://github.com/larksuite/oapi-sdk-python/blob/v2_main/README.zh.md#一键创建应用)

已有机器人可在「设置 → 飞书 IM」点击「扫码补授权」，用有应用管理权限的飞书账号确认。也可在飞书开放平台为当前应用开通「获取单聊、群组消息」（`im:message:readonly`）和「获取与上传图片或文件资源」（`im:resource`）。如果权限待发布，需发布新版本并完成飞书要求的审核。

## 手动配置

1. 在飞书开放平台创建企业自建应用，添加机器人能力，开通「获取用户发给机器人的单聊消息」和「以应用的身份发消息」权限。通过该应用的身份获取允许使用机器人的用户 Open ID。 [机器人指南](https://open.feishu.cn/document/client-docs/bot-v3/how-to-use-bot-in-feishu) · [Open ID 说明](https://open.feishu.cn/document/home/user-identity-introduction/open-id)
2. 在 Mini Harness 本地 Web UI 中打开「设置 → 飞书 IM」，填写 App ID、App Secret 和允许的用户 Open ID，启用并保存。等待页面显示已连接。使用 API Token 管理的服务也可调用 `PUT /v1/settings/feishu`。飞书会在保存长连接配置时检查客户端是否在线。 [长连接说明](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)
3. 在飞书应用的「事件与回调」中选择长连接，添加「接收消息」事件 `im.message.receive_v1` 和「卡片回传交互」回调 `card.action.trigger`。开通「发送、删除消息表情回复」权限 `im:message.reactions:write_only`，发布应用版本并确认白名单用户在应用可用范围内。已有机器人也可按这一步补充回调和表情权限。 [卡片交互配置](https://open.feishu.cn/document/feishu-cards/configuring-card-interactions) · [消息表情 API](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1#emoji-reply)

## 消息、附件与审批

同一个用户的消息会在独立会话里依次处理。助手的阶段性说明单独发送，说明前后的命令分别在各自的进度卡片内更新。运行预览会以图片或文件发送，`harness register` 登记的交付物会作为可下载附件发送。最终回复单独发送。飞书单聊的图片、文件、语音、视频及富文本中的附件使用网页端的上传流程，每条最多 8 个附件，单个 20 MiB，合计 40 MiB。飞书无法提供原始内容的消息（例如表情包）会收到改用文字、图片或文件发送的提示。

飞书会话统一使用自动审批。识别到高风险操作时，机器人会发出审批卡片，可点「同意本次」或「拒绝」。扫码创建时会请求配置卡片回调。手动接入的机器人需要按上述步骤启用回调。按钮不可用时，可用卡片里的审批码发送 `/approve <审批码>` 或 `/deny <审批码>`。

## 定时结果推送

在飞书单聊中创建的定时任务默认将最终回复和已登记的输出文件主动发送给发起人。需要审批或运行暂停时也会发送提示，审批卡和审批码可在单聊中使用。网页或终端创建的计划可以选择飞书单聊及允许名单中的接收人。 [定时任务使用说明](usage.md#定时任务)

机器人需要具备「以应用的身份发消息」权限，接收人需要在应用可用范围内。发送失败后，投递记录会保留并重试，可在网页定时任务执行记录中查看状态。消息使用固定的请求标识减少重复发送，飞书对相同标识的去重窗口有限，长时间断线后无法保证绝不重复。 [飞书发送消息接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=zh-CN)

## 单聊指令

| 指令 | 用途 |
| --- | --- |
| `/help` 或 `/commands` | 查看可用指令 |
| `/new` | 开始新会话，旧会话仍可在网页中查看 |
| `/model` | 查看当前会话使用的模型 |
| `/model list` | 列出网页中已保存的模型 |
| `/model <编号、供应商或模型名>` | 为当前飞书会话选择模型 |
| `/model default` | 恢复使用网页设置里的默认模型 |
| `/status` | 查看当前模型和任务状态 |
| `/stop` | 取消当前任务，包括待审批或排队中的任务 |

新会话使用默认模型。待处理任务结束后可以新建会话或切换模型。

## 会话与访问范围

任务使用浏览器 Worker。在网页侧栏展开「飞书对话」可查看记录、审批、恢复或取消任务。继续对话时请在飞书里发送消息。禁用连接会停止从飞书接收和回复，已创建的任务仍可在网页中操作。重新启用同一个应用后，网关继续处理已接收的消息。

飞书接入面向机器人单聊。把飞书白名单限定在信任此 Harness 实例的用户内。个人跨会话记忆开启后，同一实例中的不同会话可能访问全局记忆。
