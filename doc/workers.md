# Worker 指南

## 连接本地桌面

在要操作的桌面上安装 `python -m pip install -e '.[desktop]'`，设置下列变量，再运行 `python -m workers.desktop`。

| 变量 | 用途 |
| --- | --- |
| `MINI_WORKER_URL` | 服务器的 Worker WebSocket 地址，如 `wss://harness.example/v1/workers/ws` |
| `MINI_WORKER_ID` | 唯一的桌面节点 ID |
| `MINI_WORKER_SECRET` | 与服务端配置对应的节点共享密钥 |
| `MINI_DESKTOP_CONTROL=1` | 在设备上授权桌面控制 |
| `MINI_DESKTOP_BASH=1` | 在设备上另行授权 Bash，独立 Worker 默认关闭（`mini-harness local` 会自动开启） |
| `MINI_DESKTOP_BASH_KIND` | Windows 上选择 `git-bash` 或 `wsl` |
| `MINI_DESKTOP_BASH_PATH` | 可选的 Bash 或 WSL 可执行文件路径 |

macOS 需为操作当前桌面的进程授予屏幕录制和辅助功能权限。Windows Worker 应从已登录、未锁屏的桌面启动。当前桌面的控制使用主屏幕坐标，键入支持 ASCII。桌面文件选择对话框可以通过坐标和键盘操作。浏览器选择器及自动下载上传适用于云端浏览器。

macOS 截图需要在「系统设置 → 隐私与安全性 → 屏幕与系统音频录制」中授权启动 Worker 的应用，例如终端。授权后，从同一个应用重新启动 Mini Harness 或独立桌面 Worker。

桌面操作使用实际鼠标和键盘，每台桌面同时供一个对话使用。

Windows 上浏览器 Worker 的 Bash 与桌面 Worker 共用 `MINI_DESKTOP_BASH_KIND`（`git-bash` 或 `wsl`）和 `MINI_DESKTOP_BASH_PATH` 配置，默认使用 Git Bash。Git Bash 会把 Windows 风格的 `HOME` 和 `TMPDIR` 转换为 POSIX 路径。WSL 模式下，Worker 在命令内将两者都设为会话工作区。

### 暂停与恢复

运行 `python -m workers.desktop --pause` 可暂停 Worker。操作当前桌面时，也可以把鼠标移至主屏幕角落触发暂停。用 `python -m workers.desktop --resume` 解除本地暂停。结束 Worker 进程会断开远程控制。

### 远程连接

远程连接应使用 TLS。服务端可用 `HARNESS_WORKER_SECRETS` 的 JSON 映射为每个 Worker 配置独立密钥。WebSocket 通过双向 HMAC 握手认证，明文 WebSocket 只用于本机开发或专用 Docker 网络。

## 浏览器 Worker

Docker 中的 Worker 串行处理 Run，同一会话复用工作目录，每次 Run 使用新的 Chromium 浏览器上下文。下载路径和上传文件都相对于会话目录。各 Worker 的工作区使用独立持久卷，运行结束或 Worker 重启后保留；需由管理员按需清理，不要在会话仍需使用时删除。截图和工具轨迹保存在服务端。容器是云端的隔离边界。共享一个 Worker 容器的任务应属于同一信任域。部署时，将 Worker 与内网服务和宿主机敏感资源隔开。对不可信任务使用独立的 Worker 容器，并保留 Bash 审批。

也可以单独运行 `mini-harness serve` 和 `python -m workers.cloud` 来开发与测试。先按[无桌面安装步骤](getting-started.md#linux-无桌面模式)安装 `[cloud]` 依赖和 Chromium。为每个浏览器 Worker 设置不同的 `MINI_WORKER_ID`，即可增加并行容量。开发用 Worker 进程会以当前账号运行，其 Bash 拥有该账号的权限。

## Computer CLI

桌面和云端浏览器都支持截图、单击、双击、右键点击、移动指针、拖动、输入文本、按键和滚动。滚动量单位为像素，Windows 桌面会换算为近似的滚轮步数。

网页和 CLI 默认由 Agent 按命令选择环境。`harness browser` 控制 Harness 的无头 Chromium，`harness computer` 控制本机桌面。每条命令单独提交到 Bash 工具，Harness 在执行图形动作前应用当前审批模式。

```bash
harness browser --help
harness browser navigate https://example.com --observe
harness browser click --selector '#details' --observe
harness browser screenshot --output browser.png
```

```bash
harness computer --help
harness computer screen-info
harness computer screenshot --output screen.png
harness computer click 500 300 --observe
harness computer drag 100 200 500 600
harness computer type 'Hello World'
harness computer key Ctrl+S
harness computer scroll down 500
```

`--observe` 会在动作后返回截图。`screenshot --output` 同时保存一份到对应工作区。浏览器支持元素选择器和上传下载，文件可在同一会话中用 Bash 处理，或通过 `harness view` 预览。本机桌面独立操作当前应用，拥有自己的会话目录。固定到一个 Worker 的 API 调用继续在该工作区内执行。

自动审批会放行 Worker 支持的界面操作。桌面 Bash 与 GUI 由 Worker 分别授权，启用桌面 Bash 后，Shell 命令以当前操作系统账号执行。
