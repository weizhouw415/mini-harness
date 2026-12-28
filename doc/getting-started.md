# 安装与部署

从仓库根目录执行命令。直接安装需要 Python 3.11 或更新版本。

## macOS 桌面版

在已登录的桌面打开终端，创建虚拟环境并安装。

```bash
harness_venv="$HOME/.mini-harness/venv"
python3 -m venv "$harness_venv"
source "$harness_venv/bin/activate"
python -m pip install '.[desktop]'
mini-harness local
```

如需把构建临时文件也留在用户目录，可以在激活虚拟环境后运行下面这段命令安装，再执行 `mini-harness local`。

```bash
export PYTHONPYCACHEPREFIX="$HOME/.mini-harness/cache/python"
(
  install_dir=$(mktemp -d "$HOME/.mini-harness/install.XXXXXX") || exit
  trap 'rm -rf "$install_dir"' EXIT
  cp -R pyproject.toml harness workers "$install_dir/" &&
    python -m pip install "${install_dir}[desktop]"
)
```

## Windows 桌面版

在已登录的桌面打开 PowerShell。安装 Git for Windows 以使用默认的 Git Bash，也可[配置 WSL](workers.md#连接本地桌面)。

```powershell
py -3 -m venv "$env:USERPROFILE\.mini-harness\venv"
& "$env:USERPROFILE\.mini-harness\venv\Scripts\python.exe" -m pip install '.[desktop]'
& "$env:USERPROFILE\.mini-harness\venv\Scripts\mini-harness.exe" local
```

## 桌面权限与运行方式

在 macOS 和 Windows 上，本地启动器会启动一个桌面 Worker 和三个浏览器 Worker，并默认启用桌面控制和 Bash（`MINI_DESKTOP_CONTROL=1`、`MINI_DESKTOP_BASH=1`）。设置 `MINI_DESKTOP_BASH=0` 可关闭桌面 Bash。

操作 macOS 桌面需要为终端等启动应用授予屏幕录制与辅助功能权限。按 Ctrl+C 可停止服务和所有 Worker。 [桌面权限设置](workers.md#连接本地桌面)

## 浏览器依赖

本地启动器默认使用 Playwright 提供的独立 Chromium。首次使用前运行以下命令安装浏览器，并让安装命令与启动器使用同一个浏览器缓存目录。也可通过 `MINI_CLOUD_BROWSER_EXECUTABLE` 指定其他浏览器。

```bash
export PLAYWRIGHT_BROWSERS_PATH="$HOME/.mini-harness/cache/playwright"
python -m playwright install chromium
```

在 Windows PowerShell 中使用 `$env:PLAYWRIGHT_BROWSERS_PATH = "$env:USERPROFILE\.mini-harness\cache\playwright"`，并用虚拟环境里的 `python.exe` 执行安装命令。

## Linux 无桌面模式

安装浏览器 Worker 依赖并按上一节准备 Chromium。Linux 上 `mini-harness local` 默认启动浏览器 Worker，`--headless` 可显式选择这一模式。

```bash
python3 -m venv "$HOME/.mini-harness/venv"
source "$HOME/.mini-harness/venv/bin/activate"
python -m pip install '.[cloud]'
```

完成浏览器安装后，运行 `mini-harness local --headless`。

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

本地服务和 Worker 以 `~/.mini-harness/` 为进程工作目录，临时文件放在 `tmp/`。桌面和浏览器 Worker 的任务工作区分别位于 `workspaces/` 和 `browser-workspaces/`，可用 `MINI_WORKER_WORKSPACE_ROOT` 覆盖。Python、Playwright 和 pytest 缓存位于 `cache/` 下。

## 更新与重启

更新代码后需重启服务和 Worker 才会加载新版本。先处理正在运行、等待审批或暂停的任务，因为重启 Worker 会中断正在执行的操作，原 Run 可能无法恢复；会话工作区文件会保留。服务端与 Worker 均需更新以支持会话工作区。
