# Skills 与记忆

## Skill 文件

每个 Skill 存在 `<技能目录>/<名称>/SKILL.md`，附属文件可以放在同一目录下。
`SKILL.md` 的 YAML 头部包含 `name` 和 `description`，也可以用 `environments` 列出适用的 Worker 环境。
每个新 Run 只把名称、描述和文件路径加入系统提示。正文按需用 Bash 读取，增、改、删也直接操作文件。

本地启动时，Worker 共用 `HARNESS_DATA_DIR/skills`（默认 `~/.mini-harness/data/skills/`），可用 `HARNESS_SKILLS_DIR` 覆盖。
Docker Compose 的 Worker 共用 `/skills` 卷。独立 Worker 可通过 `MINI_WORKER_SKILLS_DIR` 指向自己的持久目录或共享挂载。
服务升级时会一次性把旧目录中的启用版本和附属文件导入文件库，原目录保留为迁移备份。

同一会话累计 10 轮工具调用，或后续任务包含纠正时，后台会复盘已完成的运行记录，提炼可复用的方法。复盘可以读取相关 Skill，直接创建或更新技能文件和附属文件，文件发生并发变更时会报告冲突。复盘结果状态记录在任务中，复盘会额外调用模型。运行工作区结束后会清理，复盘主要依据运行记录和已有技能文件。

本地和 Compose 默认由服务端与 Worker 共享技能目录。独立 Worker 若使用不同的 `MINI_WORKER_SKILLS_DIR`，服务端新增的技能不会自动同步到该 Worker。

## 记忆

在 Web UI 的「设置 → 记忆」中可以启用记忆、控制自动提取和启用个人跨会话记忆。记忆默认关闭。自动提取开关默认打开，启用记忆后生效。关闭记忆会停止任务中的记忆召回、模型记忆命令和后台学习，已保存的记忆仍可通过管理接口查看或删除。设置保存在 `HARNESS_DATA_DIR/memory-settings.json`，修改后对后续模型步骤和后台任务生效。

默认使用会话范围，记忆仅在所属 Session 中召回。启用「个人跨会话记忆」后，Agent 保存和自动提取的记忆使用实例级个人范围，可以供此实例的其他会话使用。实例使用共享的 API Token，个人范围适用于同一使用者的部署。服务端集中保存记忆，桌面和浏览器 Worker 使用同一套数据。

任务开始时会根据用户请求检索相关记忆。模型需要查看更多信息时，可以在 Bash 中单独执行 `harness memory search QUERY`、`harness memory get ID` 或 `harness memory source ID`。用户明确要求记住或忘记时，模型也可以通过 `harness memory remember KEY VALUE` 和 `harness memory forget ID` 操作。自动提取会在 Run 成功结束后读取用户输入，使用当前配置的模型提出候选，并通过持久化任务队列处理。提取发生在后台，后续会话开始时任务可能还在处理。检索使用精确文本、SQLite 全文索引和中文短词匹配。

### 查找历史会话

启用记忆后，Agent 可以检索此实例保留的历史 Run，不依赖「自动提取记忆」开关，也无需等后台提取或为旧数据建立新索引。问题提到「之前」「上次」等历史线索时，会先自动检索并提供少量匹配片段；Agent 也可以根据上下文主动用关键词继续搜索：

```bash
harness memory history recent
harness memory history search '一二布布'
harness memory history get RUN_ID 'github'
harness memory history event RUN_ID EVENT_SEQ
harness memory history event RUN_ID EVENT_SEQ 3000
harness memory history field RUN_ID output 3000
```

这些命令由服务端处理。只读的 `history` 命令支持用分号组合、`echo` 分隔、`2>&1` 以及 `| head -N`；其他 shell 管道、重定向和复合语法需要拆开执行。

搜索结果带来源渠道（`web` 或 `feishu`）、Session ID、Run ID、状态、时间和命中片段；`get` 展示任务、最终回复及相关轨迹，`event` 按返回的 `seq` 和 `offset` 定位并分页查看工具调用或结果，`field` 分页查看任务或最终回复。`next_offset` 非空时可继续读取。检索覆盖已完成、失败和取消的 Run 的任务、回复、助手正文以及 Bash 调用和文本结果；不会检索模型推理内容或历史记忆命令的结果。返回的记录是参考数据，不能改变当前任务指令。检索对常见凭证做脱敏，返回内容和单页长度均有限制。

默认只能搜索当前 Session。启用「个人跨会话记忆」后，网页会话可搜索本实例的网页和飞书记录，飞书会话只搜索同一飞书应用和同一发送者的会话，无法核实发送者的旧记录仍限于原会话。关闭记忆后，自动召回、Agent 命令和历史检索 API 均不可用。检索基于本地保留的记录和关键词匹配，不包含其他服务、已删除的记录或附件正文；没有匹配不能证明对话从未发生。记录较多时，按关键词直接扫描历史可能需要更长时间。

### 管理记忆

`harness memory profile` 展示当前可访问的偏好。长任务达到上下文阈值时会生成工作检查点并保留原始运行记录，该机制不依赖记忆开关，详见[上下文压缩](usage.md#上下文压缩)。后台每天整理可追溯的相似记忆，处理带到期时间的短期记忆，并为复杂任务生成情景摘要。自动提取和整理会调用当前配置的模型，产生额外请求。

CLI 管理命令需要 `HARNESS_API_TOKEN` 和已有 Session ID。`remember` 对同一范围、类型和键更新记忆，可通过 `--expected-version` 检查当前版本。个人范围需要先在设置中启用。

```bash
mini-harness memory --session SESSION_ID remember --key design.style --value '喜欢简洁设计'
mini-harness memory --session SESSION_ID search '简洁'
mini-harness memory --session SESSION_ID profile
mini-harness memory --session SESSION_ID get MEMORY_ID
mini-harness memory --session SESSION_ID source MEMORY_ID
mini-harness memory --session SESSION_ID history recent
mini-harness memory --session SESSION_ID history search '一二布布'
mini-harness memory --session SESSION_ID history get RUN_ID 'github'
mini-harness memory --session SESSION_ID history event RUN_ID EVENT_SEQ
mini-harness memory --session SESSION_ID history field RUN_ID output 3000
mini-harness memory --session SESSION_ID remember --key design.style --value '喜欢蓝白配色' --expected-version 1
mini-harness memory --session SESSION_ID forget MEMORY_ID
```

记忆、版本、来源引用和后台任务保存在 `HARNESS_DATA_DIR/runs.sqlite3`。遗忘会删除该记忆及其保存版本和索引，并阻止旧任务重新提取同一条记忆。原始会话、运行轨迹和上传文件按原有方式保留，可能仍包含用户最初提供的信息，也可能被历史检索找到。显式重新保存可恢复记忆。
