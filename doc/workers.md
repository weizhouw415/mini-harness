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

macOS 需为操作当前桌面的进程授予屏幕录制和辅助功能权限。Windows Worker 应从已登录、未锁屏的桌面启动。桌面坐标以主屏幕为准。macOS 支持中文和其他 Unicode 文本，键入时不改写系统剪贴板。Windows 桌面键入支持 ASCII。浏览器选择器及自动下载上传适用于内置浏览器。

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

### 按控件操作

macOS、内置 Chromium 和共享的 Chrome 网页支持 `state`。macOS 通过辅助功能读取前台窗口，浏览器读取当前页面的可访问性树。更新旧版桌面 Worker 时，重新安装 `.[desktop]` 并重启 Worker。Windows 原生桌面仍可使用截图和坐标。

以下是 Agent 通过 Bash 工具提交的独立命令。编号只作示例，每次按最新返回的控件列表选择。

| 目的 | 命令示例 |
| --- | --- |
| 查看运行中的 Mac 应用和 bundle ID | `harness computer apps` |
| 打开应用并查看前台窗口和控件 | `harness computer open-app '飞书' --state` |
| 同时读取控件和截图 | `harness computer state --observe` |
| 重新获取完整控件树 | `harness computer state --full` |
| 替换指定输入框内容并核对 | `harness computer fill --ref m3 '项目汇报' --state` |
| 点击控件并查看画面 | `harness computer click --ref m7 --observe` |
| 打开网页并读取控件 | `harness browser navigate https://example.com --state` |
| 点击网页控件并读取新状态 | `harness browser click --ref b2 --state` |

- `--state` 在执行动作后返回文字，`--observe` 返回截图。截图直接随工具结果提供，轨迹中的预览路径无法用作 Bash 文件路径。按工具路由时，桌面的 `--output` 文件也保存在单独的桌面工作区。
- `m` 指向 Mac 前台窗口，`b` 指向内置网页，`c` 指向共享 Chrome 标签页。每次输入后需重新观察，推荐附加 `--state`。同一界面中未变的控件会沿用编号，删除、替换或禁用的控件会失效。网页上的同名按钮可以分别编号。界面未暴露控件、上下文不明确或画面被截断时，用截图定位，内置网页也可用选择器。
- `fill` 替换字段内容，`value_matches` 表示写入后回读是否一致。`type` 则向当前焦点发送文本。先核实焦点，避免在输入法候选栏或其他窗口内键入。键入、选择文件和最后发送分开执行。
- `unchanged` 比较两次可见的控件树，未变化时先检查焦点和弹窗。若返回 `observation_error`，前面的操作可能已经成功，只补看状态或截图。界面文字和截图会进入工具轨迹，避免在无关窗口采集。

### 控件树增量更新

每次观察都会重新读取当前窗口或页面。首帧提供带缩进的 `state` 和版本号 `state_id`。后续 CLI 输出和模型上下文可用 `state_base` 指定基准版本，`state_diff` 按统一差异格式给出行号范围、删除行（`-`）和新增行（`+`）。空字符串表示没有变化。轨迹中仍保留当次快照，便于从上下文压缩中恢复。

窗口或文档切换、缺少基准、增量比快照更大或连续 6 次增量后自动返回完整快照。任意一次 `state --full` 都可重新建立基准。快照最多 12,000 字符，Mac 还限制为 800 个节点和约 1.5 秒的遍历时间。达到上限时标注 `state_partial` 并停止沿用该基准。网页控件树省略输入框的值，使用 `value_matches` 验证填写结果。

### 操作已经打开的 Chrome 标签页

当用户明确要求使用已有 Chrome 页面时，桌面 Worker 可通过 [Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm) 连接。用户在对应 Chrome 个人资料中安装扩展，并在每次连接时亲自选择允许共享的网页。默认使用 `Default`，其他个人资料可在启动桌面 Worker 前设置环境变量 `MINI_CHROME_PROFILE="Profile 1"`。无需开放调试端口。详见 [Playwright 连接参数](https://playwright.dev/python/docs/api/class-browsertype#browser-type-connect-over-cdp)。

下列命令由 Agent 在同一轮任务内逐条调用。连接后等待用户在 Chrome 确认，最长 90 秒。多个共享页必须显式选页。示例中的页号和控件编号以实际返回为准。

```sh
harness chrome connect
harness chrome tabs
harness chrome use 2 --state
harness chrome fill --ref c1 '项目汇报' --state
harness chrome state --full
harness chrome disconnect
```

仅接入连接时选择的 HTTP(S) 页面。新弹窗不会自动加入，所选页关闭后不会自动转到其他页面。`harness chrome` 仅操作选定网页，支持网页截图、键鼠、控件和滚动。断开连接或任务结束时保留用户的标签页。私有浏览、文件上传下载和选择器操作继续使用 `harness browser`。连接需要启用桌面 Worker 的界面操作权限，并由用户在 Chrome 里授权共享。

### 通过 Mac 文件选择框发送已有文件

1. 在 Bash 工作区确认目标文件的完整路径、大小和来源。桌面和 Bash 可能在不同机器上，先确认桌面可访问该文件。
2. 用 `open-app` 打开目标应用，核实收件人，打开文件选择框。
3. 在选择框内执行 `harness computer key Command+Shift+g --state`。确认“前往文件夹”输入框出现，再用 `fill --ref` 写入完整路径。控件不可用时，核对焦点后用 `type` 和 `--observe`。
4. 核实候选文件再按回车。选择文件后检查待发送窗口里的收件人、文件名和大小。用户已授权时，单独执行发送操作，最后查看聊天中的文件消息。只看到确认弹窗还不能判定发送成功。

自动审批会放行 Worker 支持的界面操作。桌面 Bash 与 GUI 由 Worker 分别授权，启用桌面 Bash 后，Shell 命令以当前操作系统账号执行。
