# Node.js 迁移与试用

当前版本为 `0.2.0-alpha.1`。服务、CLI、浏览器和桌面 Worker 均由 Node.js 启动，TypeScript 在安装源码时编译。npm 包只携带编译结果、网页静态资源和文档。仓库中的旧实现与旧测试暂时保留，便于比对与回退。

## 旧版运行期间试用

使用 Node.js 22.16 或更高版本和 npm，推荐 Node.js 24。在仓库根目录首次执行 `npm ci`。日常只需运行一条命令。

```bash
npx mini-harness --preview
```

打开 [预览页面](http://127.0.0.1:8010/)。第一次使用请在「设置 → 模型供应商」配置测试用的模型。另开终端可运行 `npx mini-harness --preview workers`。按 Ctrl+C 停止预览。

`--preview` 必须紧跟在 `mini-harness` 后。它启动 3 个浏览器 Worker，默认端口 8010，数据保存在 `~/.mini-harness-node-preview/`。它忽略已有的 `HARNESS_*`、`MINI_WORKER_*` 和 `MINI_DESKTOP_*` 配置，关闭桌面 Worker。后续预览会复用该目录内的新配置、任务和凭据。Bash 仍以当前操作系统用户运行，工作区并不提供系统级隔离。请勿交给不受信任的使用者。

## 正常启动

在全新环境或完成下方切换流程后，运行 `npx mini-harness`，打开 [本机页面](http://127.0.0.1:8000/)。`npm start` 与 `npx mini-harness local` 使用相同的入口。macOS、Windows 默认增加桌面 Worker。只需要浏览器时运行 `npx mini-harness --headless`。`--port 8011` 可替换监听端口，访问 CLI 时也需传入相同端口。

第一次执行浏览器操作会检查 Chromium 或 Chrome，必要时下载 Chromium；离线机器可提前设置 `MINI_CLOUD_BROWSER_EXECUTABLE`。macOS 桌面操作需要辅助功能、屏幕录制和自动化授权。Windows 需要 Git Bash 或自行配置 WSL。PDF 和视频渲染分别使用可选的 Poppler、FFmpeg，Word 和 PowerPoint 缺少 LibreOffice 时尝试提取文本。详见[安装与部署](getting-started.md)。

## 从旧数据切换

macOS 默认路径的本机部署可直接使用[登录自启部署脚本](getting-started.md#macos-登录自启)。脚本会切换原来的 launchd 服务并在首次迁移时备份整个运行目录。以下步骤适合手动切换或自定义路径部署。

1. 处理正在执行的任务和旧的后台进程，停止旧服务及所有 Worker。若有 launchd 等进程管理器，先暂停自动重启。确认旧版不再写入数据目录。仅切换端口无法隔离数据库。
2. 备份整个 `~/.mini-harness/`，连同 `data`、`workspace`、`workspaces`、`browser-workspaces` 以及自定义的外部工作区和技能目录一起备份。备份包含明文令牌，限制访问权限。macOS 可在停止服务后执行以下命令。

```bash
umask 077
cp -a "$HOME/.mini-harness" "$HOME/.mini-harness.before-node-$(date +%Y%m%d-%H%M%S)"
```

3. 核对 `MINI_HARNESS_HOME`、`HARNESS_DATA_DIR`、`HARNESS_SKILLS_DIR` 和 `MINI_WORKER_WORKSPACE_ROOT`。默认安装无需修改。Node 版使用独立的 `HARNESS_DATA_DIR` 时，工作区和 Markdown 默认也放在这个目录下。旧版若把它们放在别处，请先在副本中按原目录结构准备好文件。原来的 Worker ID 和绑定关系需要保留。
4. 运行 `npx mini-harness`。首次打开已有数据库会在数据目录的 `backups/pre-node-*.sqlite3` 创建迁移前快照，再以事务补齐表和缺少的列。自动快照只包含数据库。运行中或排队中的任务转为暂停，待审批的操作仍等待审批。启用的定时任务、记忆整理和飞书连接会恢复，可能发起外部请求。
5. 核对 `npx mini-harness workers`、`npx mini-harness sessions` 和 `npx mini-harness schedule list`。检查历史消息、附件、技能、记忆文档与常用模型后再切换自启动项。避免新旧版本并发写入，Node 启动器遇到存活的旧版 `local.pid` 或使用中的 `node.pid` 会退出。

回退时先彻底停止 Node 服务、Worker 和常驻任务，保留切换后目录的副本。将切换前完整备份恢复到原位置，再恢复原启动方式。不要把其他时间点的 SQLite 文件与当前 WAL 文件混合，也不要直接覆盖预览期间新产生的数据。

## npm 包与部署

预览包尚未发布到公共 npm 仓库。已安装依赖的源码目录可直接使用 `npx mini-harness`。若要分发本地包，运行 `npm pack`，将生成的 tgz 复制到目标机器的空目录。可直接用本地文件试用。

```bash
npx --yes --package="$PWD/mini-harness-0.2.0-alpha.1.tgz" mini-harness --preview
```

如需重复启动，在该目录安装一次。

```bash
npm install ./mini-harness-0.2.0-alpha.1.tgz
npx mini-harness
```

首次安装需要联网获取 npm 依赖或已有缓存。使用 Docker Compose 时请从源码目录构建。服务端和浏览器 Worker 分别使用 `node dist/cli.js serve` 和 `node dist/cli.js worker cloud`，沿用原有卷和端口映射。已部署的 Compose 项目应先备份数据卷并停止旧服务。

## 开发和验证

| 命令 | 用途 |
| --- | --- |
| `npm ci` | 按锁文件安装并自动构建 |
| `npm run check` | TypeScript 严格类型检查 |
| `npm run dev -- --preview` | 重新编译并启动预览 |
| `npm test` | 临时数据库、模拟模型、服务端及 Worker 回归测试 |
| `npm run test:all` | 以上测试及真实 Chromium 端到端测试 |
| `npm run test:pack` | 在空目录安装实际 npm 包并验证 npx、网页、API 和 Worker |

## 兼容性边界

- 自动测试使用本地模型响应和飞书接口替身，覆盖流式输出、表情、分阶段进度、Markdown 卡片、审批、附件与重连重试。真实 OAuth、套餐额度、扫码、消息回调和客户端显示需在目标账号验收。详见[迁移验收清单](node-verification.md)。
- 长上下文会生成会话摘要和执行检查点，保留原始事件。摘要内容和记忆整理结果随模型而异。历史查询请每次执行一条命令。
- 预览支持常见图片、HTML、文本、表格、文档和视频。缺少 Poppler 时 macOS 使用 PDFKit，缺少 FFmpeg 时使用独立的离线 Chromium 页面读取支持的视频格式。特殊格式或复杂排版需要核对原件。旧版本创建的守护进程可检查日志，Node 版不会仅凭旧 PID 终止进程。
- macOS 实际键鼠与权限、共享 Chrome 标签页、Windows 和 Docker 需要在目标环境验证。请在同一版本上配套运行服务端与 Worker。
