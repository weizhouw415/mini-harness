# Mini Harness 冗余逻辑梳理与简化建议

## 范围与基线

- 覆盖范围：`harness/`、`workers/`、`pyproject.toml`（约 6,900 行 Python）；`harness/api/web/` 前端未纳入本次评审。
- 基线：`3dddf7d`，**含当时工作区未提交的 session-model 改动**（飞书 `/model` 指令、按会话选模型）。
- 行号会随开发漂移，定位以符号名（函数/类名）为准。
- 本文只做分析，未修改任何代码。

## 总体判断

分层是清楚的：server / agent / router / worker / channel 职责明确，没有发现成块的死功能或重复实现的子系统。

真正的冗余集中在**横切规则被多处抄写**：

- 同一份配置持久化模板抄了 4 次；
- 同一组 capability 默认值抄了 6 次；
- memory 写入路径、skill 校验规则、凭证正则各有 3–4 份；
- 运行状态集合、环境名、状态标签散落在 5+ 个文件。

这类重复平时不出错，但改规则时容易漏改，导致「审批认为支持、路由认为不支持」这类隐性分叉。下面按投入产出排序。

## 优先级总览

| # | 项 | 主要位置 | 预估净删 | 风险 |
| --- | --- | --- | --- | --- |
| 1 | 配置持久化去重（同构类 + 原子写） | `harness/config.py`、`harness/channels/feishu.py` | ~70 行 | 低 |
| 2 | capability 默认值/键集合统一 | config、agent、context、workers | ~15 行 | 低 |
| 3 | memory upsert 合并 | `harness/memory/store.py` | ~35 行 | 低 |
| 4 | LLM JSON 回复解析统一 | `memory/jobs.py`、`skills/evolution.py` | ~25 行 | 低 |
| 5 | skill 规则（名称/路径/frontmatter）共享 | `harness/skills/*` | ~40 行 | 低-中 |
| 6 | computer 动作三层校验合并 | agent、computer_cli、approval | ~50 行 | 中 |
| 7 | 凭证正则统一 | memory、channels | ~20 行 | 中 |
| 8 | memory FTS 取舍 | `harness/memory/store.py` | ~30 行 | 中（有语义差异） |
| 9 | 状态/环境/标签字面量统一 | storage、agent、approval、router、channels | ~20 行 | 低 |
| 10 | 零散清理（死参数、空 except、魔数等） | 多处 | ~30 行 | 低 |

---

## P1：优先处理（收益高、风险低）

### 1. 配置持久化：两个同构类 + 4 份原子写

`CapabilityConfig`（`harness/config.py:140-173`）与 `MemoryConfig`（`harness/config.py:176-209`）除 `path`、`DEFAULTS`、错误文案外逐行相同：都是「读 JSON → 校验布尔 → `values` 返回副本 → `save` 原子写」。

同一套 `NamedTemporaryFile → replace` 原子写抄了 4 次：

- `harness/config.py:84-96`（`ModelConfig._write`）
- `harness/config.py:164-172`（`CapabilityConfig.save`）
- `harness/config.py:200-208`（`MemoryConfig.save`）
- `harness/channels/feishu.py:330-338`（`FeishuService.save`）

**建议**

```python
# harness/config.py
def atomic_write_json(path: Path, payload, *, prefix: str) -> None: ...

class BoolSettings:
    DEFAULTS: dict[str, bool]
    def __init__(self, path: Path, label: str): ...
    @property
    def values(self) -> dict[str, bool]: ...
    def save(self, values: dict[str, bool]) -> None: ...

class CapabilityConfig(BoolSettings):
    DEFAULTS = {"view": True, "register": True, "computer_use": True}

class MemoryConfig(BoolSettings):
    DEFAULTS = {"enabled": False, "automatic": True, "personal": False}
```

`ModelConfig._write` 与 `FeishuService.save` 改调 `atomic_write_json`。

**收益**：约 70 行；校验规则单一来源，避免两个配置类各自演化。

### 2. capability 默认值与键集合：6 处

同一个 `{"view", "register", "computer_use"}` 词汇表和默认值出现在：

- `harness/config.py:143`（`CapabilityConfig.DEFAULTS`）
- `harness/core/agent.py:108`（`_loop` 兜底）
- `harness/core/context.py:24`（`build_tools` 兜底）
- `harness/core/context.py:96`（`build_messages` 兜底）
- `workers/common/artifacts.py:46`（`DEFAULT_CLI_CAPABILITIES`）
- `workers/common/transport.py:147`（`_Runtime.execute` 对键集合的校验）

**建议**：放到 `harness/execution/protocol.py`（已承载 wire 常量）或新建 `harness/capabilities.py`：

```python
CLI_CAPABILITY_KEYS = ("view", "register", "computer_use")
DEFAULT_CLI_CAPABILITIES = {key: True for key in CLI_CAPABILITY_KEYS}
```

worker 侧已依赖 `harness.execution.protocol`、`harness.artifacts.files`，依赖方向没问题。

**风险点**：现在新增一个能力名要同步 6 处；漏改 `transport.py` 会让 worker 拒绝服务端下发的开关，表现为「能力设置无效」。

### 3. memory 写入逻辑两份

`MemoryStore.remember`（`harness/memory/store.py:97-149`）与 `apply_extracted`（`harness/memory/store.py:221-270`）中「查现有行 → 版本自增 → 写 `memories`/`memory_versions`/`memory_events` → 写 evidence → 同步 FTS」这段几乎逐行相同。

**建议**：抽私有方法，两处调用。

```python
def _upsert(self, db, *, session_id, scope, scope_id, kind, key, content,
            source_run_id=None) -> tuple[str, int]: ...
```

顺带收掉 `memory/jobs.py:211` 对私有 `self.memories._scope_id(...)` 的调用，改为 store 的公开方法。

**收益**：约 35 行；memory 的写入语义（版本号、tombstone、evidence）只有一个实现。

### 4. LLM 返回 JSON 的代码围栏解析：4 份

同一套「取 `content` → 长度校验 → 去 ``` 围栏 → `json.loads` → 形状校验」抄了 4 次：

- `harness/memory/jobs.py:34-40`（`_candidates`）
- `harness/memory/jobs.py:185-190`（episode 摘要）
- `harness/memory/jobs.py:258-261`（dream 合并提案）
- `harness/skills/evolution.py:111-118`（`_proposal`）

另外 `skills/evolution.py:205-208` 为了取 `files` 字段，把 `_proposal` 已经解析过的同一段字符串又解析了一次。

**建议**：`harness/core/llm.py` 增加

```python
def parse_json_reply(reply: dict, *, limit: int = 32_000) -> dict: ...
```

并让 `_proposal` 直接返回 `files`，`review_skills` 不再二次解析。

### 5. skill 规则三套

| 规则 | 位置 |
| --- | --- |
| 名称正则 `[a-z0-9]+(?:-[a-z0-9]+)*` | `skills/evolution.py:17`、`skills/profiles.py:9`、`skills/publication.py:12` |
| 支持文件目录白名单 `references/scripts/templates` | `skills/evolution.py:161`、`skills/evolution.py:217`、`skills/publication.py:91`（`skills/migration.py:37` 另有 legacy `assets`） |
| frontmatter 解析 + name/description 校验 | `skills/evolution.py:131-143`、`skills/publication.py:25-35` |

**建议**：新建 `harness/skills/schema.py` 存放纯校验函数：`is_valid_name()`、`split_support_path()`、`parse_frontmatter()`、`validate_document()`。

**注意**：`publication` 的二次校验是**有意的信任边界**（发布器不能信任 reviewer 的输出），保留二次调用，只是改为调用同一组纯函数。`migration.py` 的 `assets` 是旧目录兼容，保留其额外分支。

---

## P2：中等收益（涉及语义，先定调再动）

### 6. computer 动作被校验三遍

- `parse_computer_command`（`harness/execution/computer_cli.py:170-253`）已完整校验动作、坐标、selector、URL、滚动方向、路径。
- `Agent._dispatch_event`（`harness/core/agent.py:403`）对同一 action 再调 `_validate_computer`（`harness/core/agent.py:449-487`）。
- `_route_computer`（`harness/core/agent.py:490-507`）又查 target/能力。
- `decide_approval`（`harness/core/approval.py:33-40`）再重复一遍 `computer_targets`/`actions` 查找与 `screen_info → screenshot` 映射。

CLI 路径上这三层的规则集合高度重叠；其中 `_validate_computer` 对 parser 产出的 action 恒为通过（等于空跑）。

**建议**：

- parser 只负责 CLI 语法/字面量；
- 新增 `resolve_computer_action(args, capabilities)`，一次完成语义校验 + target 解析 + 能力查询；
- `_dispatch_event` 与 `decide_approval` 共用它。

**收益**：约 50 行；更重要的是审批判定与实际路由不会再各自演化。

**注意**：保留对历史持久化的 native `computer_use` 参数的校验路径（`Agent._arguments` → `_validate_computer` 那条分支仍需覆盖旧事件）。

### 7. 凭证正则 4 套

| 用途 | 位置 |
| --- | --- |
| 拒绝保存含凭证的 memory | `harness/memory/store.py:11-17`（`_CREDENTIAL`） |
| 抽取阶段过滤 | `harness/memory/jobs.py:26`（`_SECRET`） |
| 发往 memory job 前脱敏 | `harness/memory/redaction.py:6-11` |
| 飞书进度卡片脱敏 | `harness/channels/feishu_progress.py:32-40` |

**建议**：上移为 `harness/redaction.py`，共享词表，对外暴露两个策略明确的函数：

```python
def contains_secret(text: str) -> bool          # 用于「拒绝」
def redact_inline(text: str, replacement: str) -> str   # 用于「脱敏」
```

策略保持分离（拒绝 vs 脱敏 vs 中文占位符），但词表与 URL 凭证规则共享，避免四处各自补规则。

### 8. memory 的 FTS：不是纯冗余，需要决策

现状（`harness/memory/store.py`）：

- 建表 76-82；写入同步 147-148、267-268；删除同步 174；`memory/jobs.py:290`、`317` 各一处；
- `search` 里 FTS 子句（198）与逐词 `LIKE` 子句（200-203）以 `OR` 并列，最终排序又在 Python（207-219）重算。

**实测结论**：对中文/英文常见查询，两条路径结果完全一致；**唯一差异是非 ASCII 大小写**（内容 `CAFÉ`、查询 `café`）——FTS 能命中，`LIKE` 不能。

**因此不能直接删**。两个方向二选一：

- 保留 FTS：加注释写明它承担 Unicode 大小写不敏感匹配，并把 6 处维护收敛为 `_index_memory(db, memory_id, key, content)` / `_unindex_memory(db, memory_id)`；
- 删除 FTS：接受（或改用归一化列实现）非 ASCII 大小写不敏感，同时删掉 `self.fts` 的全部分支和 4 处表维护。

无论哪种，`search` 的 SQL 里 FTS 与 LIKE 并列这一点值得注明：它不会缩小结果集，只影响边界行为。

### 9. 状态 / 环境 / 标签字面量

- **活跃状态集合**：`harness/storage/sqlite.py:86`（唯一索引条件）、`:413`、`:435`；`harness/api/server.py:546`（cancel）。
- **环境名**：`harness/core/agent.py:488`、`harness/core/approval.py:16-17`、`harness/execution/router.py:361-365`、`workers/cloud/worker.py:38`、`workers/desktop/worker.py:58`。
- **状态中文标签**：`harness/channels/feishu_progress.py:10-18`（`_RUN_STATUS`）与新加的 `harness/channels/feishu.py:42-45`（`TASK_STATES`）已是两份。

**建议**

```python
# harness/storage/sqlite.py
ACTIVE_RUN_STATUSES = frozenset({"queued", "running", "paused", "awaiting_approval"})
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})

# harness/execution/protocol.py
CLOUD_ENV = "cloud-browser"
DESKTOP_ENVS = frozenset({"macos-desktop", "windows-desktop"})
def target_for_environment(environment: str) -> str: ...

# harness/channels/feishu_progress.py（或共享位置）
def status_label(status: str | None, default: str = "进行中") -> str: ...
```

新增 run 状态或新环境时，从改 5 处变成改 1 处。飞书的标签表刚出现第二份，趁没扩散合并最划算。

---

## P3：低风险清理

- **`_deliver` 的 bash 两分支**（`harness/core/agent.py:362-368`）：只差是否传 `cli_capabilities`，而 `WorkerManager.bash` 接受 `None` 并自行省略该字段，可合并为一次调用。需同步更新测试 fake（`tests/test_approvals.py` 的 `ApprovalWorker.bash`）签名。
- **`Agent._arguments` 的 `previous_request` 参数**（`harness/core/agent.py:428`）：生产代码从不传（唯一调用在 `:390`），resume 路径已在 `_dispatch_event`（`:384-386`）直接返回记录的请求；只有 `tests/test_approvals.py:250` 覆盖它。建议删参数与该断言。
- **空操作异常块**：`harness/skills/publication.py:67-70` 的 `except BaseException: raise` 只带注释，可删（注释移到上方）。
- **仅测试使用的模块常量**：`harness/core/context.py:42` 的 `TOOLS = build_tools()` 只被 `tests/test_tool_context.py` 引用；移入测试或加注释说明用途。
- **保留工作区前缀检查 3 份**：`harness/execution/computer_cli.py:141-145`、`workers/common/artifacts.py:178-185`、`workers/common/artifacts.py:282-284`。抽 `is_reserved_workspace_path(path)` 到 `harness/artifacts/files.py`（worker 已依赖该模块）。
- **重复错误文案**：`harness/execution/router.py:355-357` 与 `:378`、`:383` 的 WorkerUnavailable 文案重复，可共用常量。
- **同名不同值的尺寸常量**：`harness/artifacts/preview.py:29` `MAX_IMAGE_BYTES = 768K` vs `harness/execution/protocol.py:14` `MAX_IMAGE_BYTES = 8M`；`harness/core/multimodal.py:21/26/39/80` 另有 `32`、`8200`、`768K`、`12M` 魔数。建议改名 `MAX_PREVIEW_IMAGE_BYTES`，并让 multimodal 引用 protocol/artifacts 常量而非字面量。
- **空 optional extra**：`pyproject.toml:19` 的 `feishu = []`；依赖已在主 `dependencies`，若无安装文档引用可删。
- **新增的 session provider 方法**：`harness/storage/sqlite.py:144/151/158` 各自重复 `self.connect() if db is None else nullcontext(db)`；加一个私有 `_connection(db)` contextmanager，`FeishuInbox.session_for` 的「递归带 db」写法也可统一成同一模式。

---

## 有意保留、不建议合并的重复

- `publication.py` 对 reviewer 输出的二次校验（信任边界）。
- `workers/common/browser.py` 与 `workers/desktop/worker.py` 各自的 action 分派（不同后端的实现差异，合并只会增加抽象层）。
- `approval_shell.py` 的 `is_safe_bash` 与 `destructive_command_reason` 两套词法分析（目的不同：一个是白名单只读命令，一个是黑名单破坏性命令）。
- `transport.py` / `router.py` 两侧对 worker 消息的独立校验（跨进程信任边界）。

---

## 建议实施顺序

**PR 1（纯机械，先做）**：第 1、2、3、4 项 + P3 中的空 except、保留前缀 helper、尺寸常量改名。
预计净删 150–200 行，不改任何外部行为。

**PR 2**：第 5、9 项（skill schema 共享、状态/环境常量），需同步 `tests/test_skill_*`。

**PR 3（需先定语义）**：第 6 项 computer 校验统一；第 7 项凭证词表；第 8 项 FTS 取舍。

每步验证：

```bash
python -m pytest -q
# 局部快速验证
python -m pytest tests/test_approvals.py tests/test_memory_store.py tests/test_computer_cli.py -q
```

> 备注：评审期间跑过一次全量测试，除 `tests/test_memory_integration.py` 中一个用例（单独重跑可通过，疑似时序相关）外全部通过；当时工作区仍在被并发修改，该结果不作为最终结论。
