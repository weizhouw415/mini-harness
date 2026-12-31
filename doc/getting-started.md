# 安装与部署

使用 Node.js 22.16+ 和 npm，推荐 Node.js 24。以下命令从仓库根目录执行。已有旧版数据时先阅读[迁移与回退](node.md)。

## macOS 桌面版

在已登录的桌面打开终端，首次安装会自动编译。

```bash
npm ci
npx mini-harness
```

### macOS 登录自启

在已登录的用户桌面，从源码仓库执行以下命令。第一次使用先完成 `npm ci`。若已有手动启动的前台服务，请先按 Ctrl+C 停止。脚本可以接管原来的 Mini Harness 登录项及临时服务。

```bash
npm run deploy:macos
npm run service:status
```

部署会编译 TypeScript，将运行文件和锁定版本的生产依赖安装在 `~/Library/Application Support/mini-harness/releases/` 的独立目录中。切换前检查当前任务和端口归属。首次从旧版切换时，脚本会在旧进程退出后把 `~/.mini-harness/` 和原始 plist 备份到 `~/Library/Application Support/mini-harness/backups/` 下。备份含本机凭据，请妥善保管。后续部署保留上一个版本的启动配置和程序目录。

登录图形桌面时，launchd 从 `~/Library/LaunchAgents/local.mini-harness.plist` 直接启动已部署的 Node 程序，监听 [127.0.0.1:8000](http://127.0.0.1:8000/)。启动无需下载依赖。异常退出后由 launchd 重试。桌面控制依赖已登录的图形会话。若系统要求，为新的 Node 进程授予相应桌面权限。

- 更新源码后运行 `npm run deploy:macos`，有依赖变动时先运行 `npm ci`。
- 仅重启当前已部署的版本，可在「设置 → 后台运行」点击「重启服务」，也可运行 `npm run service:restart`。编辑源码或重新编译不会直接修改运行中的版本。
- 用 `npm run service:status` 检查进程、API、四个 Worker 和飞书连接。日志位于 `~/Library/Logs/mini-harness/local.log` 和 `local.error.log`。
- 服务已运行时直接打开网页。需要同时试用源码可运行 `npx mini-harness --preview`，使用独立的 8010 端口和数据目录。

## Windows 桌面版

在已登录的桌面打开 PowerShell，运行相同的两条命令。安装 Git for Windows 提供 Git Bash。WSL 配置见 [Worker 指南](workers.md#连接本地桌面)。Windows 的实际桌面操作和文件交付仍需在目标机器上验收。

## 桌面权限与运行方式

本地启动器在 macOS 和 Windows 上会启动一个桌面 Worker 和三个浏览器 Worker，默认启用桌面控制和 Bash。设置 `MINI_DESKTOP_BASH=0` 可关闭桌面 Bash。使用 `npx mini-harness --headless` 可停用桌面 Worker。浏览器 Worker 仍然能以当前用户权限运行 Bash。

操作 macOS 桌面需要为终端等启动应用授权屏幕录制、辅助功能及相应的自动化权限。按 Ctrl+C 可停止服务和 Worker。显式创建的常驻任务可跨重启运行。[桌面权限设置](workers.md#连接本地桌面)

## 浏览器依赖

首次需要网页操作时按顺序查找 `MINI_CLOUD_BROWSER_EXECUTABLE`、匹配的 Playwright 缓存、常用路径的 Chrome 或 Chromium。均不可用时尝试下载 Chromium Headless Shell。离线部署可提前指定可执行文件或在源码目录执行 `npx playwright install chromium --only-shell`。安装与运行时请使用同一个 `PLAYWRIGHT_BROWSERS_PATH`。Linux 还需要浏览器运行库。

## Linux 无桌面模式

Linux 默认启动三个浏览器 Worker。安装依赖后可直接运行 `npx mini-harness --headless`。仅需 API 服务时使用 `npx mini-harness serve`，提前设置 `HARNESS_API_TOKEN` 和 `HARNESS_WORKER_SECRET` 并单独启动 Worker。

## Docker Compose

Docker Compose 会启动三个独立的浏览器 Worker。将 [`.env.example`](../.env.example) 复制到 `~/.mini-harness/compose.env`，填入 API 和 Worker 密钥及支持 OpenAI Chat Completions 工具调用与图片输入的模型配置。

```bash
docker compose --env-file "$HOME/.mini-harness/compose.env" up --build
```

API 默认只监听宿主机的 `127.0.0.1:8000`。可在 `compose.env` 中设置 `HARNESS_PORT` 更换宿主机端口。CLI 连接方式见[使用指南](usage.md#命令行)。容器工作区和运行边界见 [Worker 指南](workers.md#浏览器-worker)。

## 配置模型

在[本地 Web UI](http://127.0.0.1:8000/) 打开「设置 → 模型供应商」。ChatGPT 套餐和各个 API 供应商在同一个列表中，点击任意一行即可管理。要更换本机默认模型，点击「切换模型」，按供应商或模型名搜索，选中后点击「确认切换」。

### 在本机使用 ChatGPT 套餐

1. 点击「ChatGPT 套餐」一行。
2. 点击 **Continue with ChatGPT**。在 OpenAI 页面选择账号和工作空间，授权 Mini Harness 使用套餐。浏览器会返回本机临时回环端口。窗口未打开时可点「打开登录页」。
3. 回到设置页，选择账号可用的模型，点击「启用套餐」。输入框附近显示「正在使用 ChatGPT 套餐」。测试按钮会消耗额度。
4. 要改回 API 模式，在「切换模型」中选择 API 供应商下的模型并确认。退出 ChatGPT 后如果套餐仍被选中，需手动重新登录或切回 API，避免意外计费。

登录时浏览器和服务应当在同一主机。可用 [mini-harness model](usage.md#全局默认模型) 切换默认模型。飞书可单独[绑定本人私聊](feishu.md#在飞书切换-chatgpt-套餐)，定时任务和外部 API 使用原 API 配置。若账号仅完成身份验证，请重新授权套餐。若已达限额，请检查 [ChatGPT 用量设置](https://chatgpt.com/settings/usage)，调整后手动恢复请求。可用性以账号、工作空间和 OpenAI 当时提供的模型为准。

本机凭据保存在 `HARNESS_DATA_DIR/siwc/`，默认位于 `~/.mini-harness/data/siwc/`。令牌文件按账号分开，在 macOS 和 Linux 上仅文件所有者可读写，内容未经额外加密。不要将该目录共享、上传到仓库或交给不受信任的同账户进程。退出时删除本机会话并尝试撤销远端刷新令牌，保留注册标识，供同一账号重新登录。原 API 密钥仍由 `model.json` 管理。

关于工具调用、流事件和计费边界，见 [Chat Completions 和 Responses API 有什么区别？](chat-completions-vs-responses.md)。

### 配置 API 供应商

点击「添加 API 供应商」，填写供应商名称、OpenAI 兼容的 Base URL、模型名及服务需要的 API Key。每个供应商可以配置多个模型。切换到某个 API 模型后，该模型也会成为对应供应商的默认模型。

可从 OpenAI 兼容的 `/models` 接口获取模型列表，也可手动填写。连通性验证会向所选模型发送一次简短请求，可能产生用量。启用供应商或更改默认模型后，使用默认配置的后续模型请求（包括进行中任务的下一次请求）使用该配置。飞书 `/model list` 可按会话选择已配置的具体模型。

设置保存在 `HARNESS_DATA_DIR/model.json`。启动时优先读取已保存的配置，配置文件缺失时使用环境变量。已有的单模型配置会自动保留为一组供应商配置。

## 本地数据与配置

首次运行 `mini-harness local` 会创建 `~/.mini-harness/` 和所需目录，并在 `data/local.env` 中生成 API Token 和 Worker 密钥。后续启动会沿用文件，显式设置的 `HARNESS_API_TOKEN` 和 `HARNESS_WORKER_SECRET` 环境变量优先。

会话数据库、上传文件、任务产物和配置默认保存在 `~/.mini-harness/data/`。可用 `HARNESS_DATA_DIR` 指定其他数据目录，启动器也从该目录读取 `local.env`。已有仓库内 `.harness/` 数据的用户可先停止服务，再将整个目录移到 `~/.mini-harness/data/`。如果目标目录已有数据，应先备份并选择要使用的目录。

默认的桌面和浏览器工作区分别位于 `~/.mini-harness/workspaces/` 和 `~/.mini-harness/browser-workspaces/`，可用 `MINI_WORKER_WORKSPACE_ROOT` 覆盖。使用独立的 `HARNESS_DATA_DIR` 时，Node 版默认把工作区放在该目录下。旧版自定义部署请核对工作区路径。

## 更新与重启

在 macOS 和 Linux 上用 `npm start` 或 `mini-harness local` 启动后，可以在本机网页的「设置 → 后台运行」点击「重启服务」。确认后，Mini Harness 和本机 Worker 会一起重启，页面自动重连并保留输入框中的草稿。有排队、运行中、待审批的任务或正在运行的非常驻后台任务时，服务会拒绝重启。

更新代码后需重启服务和 Worker 才会加载新版本。先处理正在运行、等待审批或暂停的任务，因为重启 Worker 会中断正在执行的操作，原 Run 可能无法恢复；会话工作区文件会保留。服务端与 Worker 均需更新以支持会话工作区。
