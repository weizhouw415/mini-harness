# Skills 与记忆

## Skill 文件

每个 Skill 存在 `<技能目录>/<名称>/SKILL.md`，附属文件可以放在同一目录下。
`SKILL.md` 的 YAML 头部包含 `name` 和 `description`，也可以用 `environments` 列出适用的 Worker 环境。
每个新 Run 只把名称、描述和文件路径加入系统提示。正文按需用 Bash 读取，增、改、删也直接操作文件。

本地启动时，Worker 共用 `HARNESS_DATA_DIR/skills`（默认 `~/.mini-harness/data/skills/`），可用 `HARNESS_SKILLS_DIR` 覆盖。
Docker Compose 的 Worker 共用 `/skills` 卷。独立 Worker 可通过 `MINI_WORKER_SKILLS_DIR` 指向自己的持久目录或共享挂载。
服务升级时会一次性把旧目录中的启用版本和附属文件导入文件库，原目录保留为迁移备份。

同一会话累计 10 轮工具调用，或后续任务包含纠正时，后台会复盘已完成的运行记录，提炼可复用的方法。复盘可以读取相关 Skill，直接创建或更新技能文件和附属文件，文件发生并发变更时会报告冲突。复盘结果状态记录在任务中，复盘会额外调用模型。复盘主要依据运行记录和已有技能文件；会话工作区跨轮保留。

本地和 Compose 默认由服务端与 Worker 共享技能目录。独立 Worker 若使用不同的 `MINI_WORKER_SKILLS_DIR`，服务端新增的技能不会自动同步到该 Worker。

## 记忆

### 记忆管理流程

假设你上次说过「记住，以后先给结论」，今天又说「继续昨天的部署」。这两句话需要两种不同的信息。前一句是长期偏好，可以写进 `USER.md`。后一句需要上次部署的进度，Agent 会按需查找近期日记、工具环境和相关运行记录。

下图展示了**启用记忆、自动提取记忆和个人跨会话记忆**后的完整流程。

![Mini Harness 记忆管理流程。回答前从共享文档、个人文档和 SQLite 读取相关内容，去重后加入模型上下文。新记忆写入 SQLite，同步到个人文档和日记，由 Dream 每日整理。](assets/memory-flow.svg)

- **读取**时，Agent 先确定当前用户能使用哪些个人记忆，再把相关内容与当前会话和任务进度合并。文档中已经出现的记忆不会重复占用上下文。
- **写入**时，用户可以明确要求记住一条信息。使用 API 模型的任务成功完成后，后台还会从用户输入中提取值得保留的信息。SQLite 保存记忆及其来源，个人文档只收录精选内容。
- **整理**时，Dream 每天合并重复项，暂停自动召回相互冲突的版本。手动修改的个人文档条目会保留，三份共享文档只由用户维护。

### 开关与使用范围

在 Web UI 的「设置 → 记忆」中可以启用记忆、控制自动提取和启用个人跨会话记忆。记忆默认关闭。自动提取开关默认打开，启用记忆后生效。关闭记忆会停止任务中的记忆召回、模型记忆命令和后台学习，已保存的记忆仍可通过管理接口查看或删除。设置保存在 `HARNESS_DATA_DIR/memory-settings.json`，修改后对后续模型步骤和后台任务生效。

默认使用会话范围，记忆仅在所属 Session 中召回。启用「个人跨会话记忆」后，Agent 保存和自动提取的个人记忆可以跨会话使用。网页和 CLI 共用一个本机用户，飞书按应用和发送者分别保存。飞书创建的定时任务沿用创建者的个人记忆。无法验证身份的旧飞书会话只在本会话使用。服务端集中保存记忆，桌面和浏览器 Worker 使用同一套数据。

升级时，系统根据已有来源将能确认来自同一飞书用户且最新内容有对应证据的全局记忆移到该用户的范围。混合来源或缺少来源的旧记忆保留在本机用户范围。会话记忆不自动变成个人记忆。Web 端仍可搜索整个实例的历史记录。持有管理令牌的客户端可指定会话，桌面 Worker 也可能具有本机文件访问能力。需要严格租户隔离时应使用独立运行环境。

### 编辑 Markdown 记忆

在本机网页进入 **设置 → 记忆 → 管理文档**。选择文件后可以编辑 Markdown、预览、重新加载、还原旧版本或恢复默认模板。文件按 UTF-8 保存，上限为 64 KiB。保存时如果其他编辑器或自动整理已更新文件，界面会保留草稿并提示重新加载。可以直接编辑本机文件，服务端在下次读取时记录外部变更。不要在文档中放密码或令牌，系统只拦截部分常见凭证格式。

默认目录是 `~/.mini-harness/workspace/`。自定义数据目录时使用 `HARNESS_DATA_DIR/workspace/`。首启生成六份模板，已有文件会保留。飞书个人文件保存在 `workspace/owners/<散列值>/`，网页编辑器只管理共享文件和本机用户的个人文件。

| 文档 | 主对话模型的加载条件 | 维护方式 | 估算 Token 上限 |
| --- | --- | --- | ---: |
| `SOUL.md` | 启用记忆 | 人格和交流原则，所有渠道共享，手动维护 | 500 |
| `IDENTITY.md` | 启用记忆 | 名字、角色和语言，共享，手动维护 | 150 |
| `AGENTS.md` | 启用记忆 | 工作和协作规范，共享，手动维护 | 800 |
| `USER.md` | 同时启用个人跨会话记忆 | 个人画像和偏好 | 800 |
| `MEMORY.md` | 同时启用个人跨会话记忆 | 长期项目、决策和经验 | 1,000 |
| `TOOLS.md` | 开启个人记忆，涉及工具、环境或已开始使用工具 | 工具和环境经验 | 500 |
| `memory/YYYY-MM-DD.md` | 开启个人记忆，提及近期工作、历史或继续任务 | 最近两份可用日记 | 共 800 |

每个主对话步骤重新读取所需文件。文档作为参考数据进入上下文，不能授予工具权限或覆盖当前指令。文档正文最多占上下文字符预算的五分之一，SQLite 补充召回最多占十分之一，发生上下文溢出时会进一步缩减。Token 预算按字符估算，长文档优先保留前面的手写内容。后台提取和整理模型不会加载整套文档。

### 自动整理、修改与遗忘

三个开关全部开启时，启动、重新启用、保存个人记忆和后台整理都会更新文档。系统从每个用户最近 200 条非短期记忆中选取偏好、事实、项目经验和工具知识，按记忆更新时间（UTC）生成有内容的日记。复杂任务的情景摘要会进入日记，普通聊天不会逐字写入。每日 Dream 在同一范围、同一类别内比较有来源的条目，合并重复项，挑选长期经验和工具知识。检测到冲突的版本会暂停自动召回，可通过管理命令检查并更新或删除相应条目。

每条自动生成的列表项都记录对应的 SQLite 记忆 ID。手动修改或删除自动条目后，后台不会把同一条原文重新加回该文档。**编辑文档不会删除数据库记录**。要彻底移除已保存的条目请使用 `forget`。系统同时清理关联的自动条目、文档历史版本和同一用户个人文档中的整行原文。手工改写的段落、三份共享文档和原始会话仍保留。文件暂时不可写时，下次读取会重试清理。

### 召回与可选语义检索

任务开始时根据用户请求检索相关记忆，排除已经注入的文档条目。排序考虑文本匹配、记忆类型、新旧程度、近期使用频率及类别多样性。模型需要查看更多信息时，可以在 Bash 中单独执行 `harness memory search QUERY`、`harness memory get ID` 或 `harness memory source ID`。

记忆命令无需审批。打开自动提取后，Agent 可以通过 `harness memory remember KEY VALUE` 保存或更正用户直接表达的长期偏好，无需特意说「记住」。关闭自动提取后，只在用户明确要求时写入。用 `harness memory forget ID` 删除记忆始终需要用户明确要求。已遗忘的条目不会自动写回。

自动提取会在使用 API 模型的 Run 成功结束后读取用户输入，使用配置的模型提出候选，并通过持久化任务队列处理。提取发生在后台，后续会话开始时任务可能还在处理。遗忘请求跳过自动提取。

默认使用本地文本检索。需要语义召回时，在服务进程环境、本地 `HARNESS_DATA_DIR/local.env` 或 Compose 的 `.env` 中同时设置以下前两项并重启。请选用可信的 OpenAI 兼容服务。

```dotenv
HARNESS_MEMORY_EMBEDDING_BASE_URL=http://127.0.0.1:8080/v1
HARNESS_MEMORY_EMBEDDING_MODEL=your-embedding-model
HARNESS_MEMORY_EMBEDDING_API_KEY=
```

配置后，自动召回会向该服务的 `/embeddings` 发送查询和最多 100 条可见记忆的未缓存片段（每条最多 512 字符）。向量按记忆版本和模型缓存在 SQLite，遗忘时级联删除。未配置、查询超过 2,000 字符、疑似含凭证或服务不可用时使用本地检索。独立的向量接口密钥可留空，不会借用对话模型的密钥。手动搜索和历史搜索仍使用本地关键词检索。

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
