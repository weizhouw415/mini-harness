# AnyConnect VPN 连接、登录和断开实验

适用于这台 Apple Silicon Mac 上的 Cisco AnyConnect 5.1.16264（iPhone/iPad 版）。先在 Mac 的终端验证 VPN 操作，再用 Mini Harness 的本机桌面 Worker 重复。当前已验证的是 VPN 状态查询。连接、登录及断开以你实验时的结果为准。

## 1. 确认 VPN 配置和初始状态

打开 Mac 的终端，运行下面的命令。后续终端命令沿用同一个窗口里的 `vpn_id`。

```bash
/usr/sbin/scutil --nc list
vpn_id='D9C4DC01-0CB0-426E-9E9C-721F3B396066'
/usr/sbin/scutil --nc status "$vpn_id" | /usr/bin/head -n 1
```

第一条命令列出 VPN 配置。这台 Mac 上已识别到 `com.cisco.anyconnect`。如果列表中的 ID 与示例不同，核对配置名后把 `vpn_id` 改成你要操作的那条配置的 ID。`Disconnected` 表示可以开始连接实验。如果已经是 `Connected`，可以先验证第 4 步，再回来测连接。断开会中断正在使用 VPN 的应用。

## 2. 发起连接

```bash
/usr/sbin/scutil --nc start "$vpn_id"
/usr/sbin/scutil --nc status "$vpn_id" | /usr/bin/head -n 1
```

`Connecting` 表示正在连接，稍等几秒后重查。`Connected` 表示隧道已建立，可以进入第 4 步。如果出现登录提示，按第 3 步操作。

如果 `start` 报错，或者状态一直是 `Disconnected` 且没有登录提示，打开 AnyConnect，确认选中同一条 VPN 配置，然后在应用里点击连接。这样可以验证应用界面能否完成连接。

```bash
/usr/bin/open -a /Applications/AnyConnect.app
```

## 3. 登录并确认连接

1. 如果 AnyConnect 弹出登录框，在应用里填写账号和密码。若网关打开浏览器或登录窗口，按组织的 SSO 流程登录，并在需要时完成 MFA。如果已直接连接，本次无需手动登录。
2. 登录完成后回到终端，运行下面的命令。预期返回 `Connected`。如果仍是 `Connecting`，稍后再查。如果回到 `Disconnected`，查看 AnyConnect 界面上的错误提示。
3. 如果你有一个平时通过 VPN 才能打开的内部页面，用浏览器访问一次，确认 VPN 连通性。

```bash
/usr/sbin/scutil --nc status "$vpn_id" | /usr/bin/head -n 1
```

在 Harness 实验里，密码、验证码和 MFA 确认由你直接在官方界面完成。让 Harness 在发起连接后结束当前任务，等你登录完，再发一条单独的状态查询任务。

## 4. 断开并确认结果

```bash
/usr/sbin/scutil --nc stop "$vpn_id"
/usr/sbin/scutil --nc status "$vpn_id" | /usr/bin/head -n 1
```

预期返回 `Disconnected`。如果出现 `Disconnecting`，稍等几秒再查。如果 `stop` 报错或状态持续为 `Connected`，在 AnyConnect 界面点击断开，再用同一条 `status` 命令确认。若断开后自动重连，记录状态变化并检查应用是否启用了按需连接。

## 5. 在 Mini Harness 中复验

如果用 `mini-harness local` 启动服务，在当前无运行任务时停止本地实例，然后在已激活 Mini Harness 虚拟环境的同一个终端里启动。若你使用独立 Desktop Worker，在启动 `python -m workers.desktop` 的环境里设置同一个变量。 [桌面 Worker 配置](../doc/workers.md#连接本地桌面)

```bash
MINI_DESKTOP_BASH=1 mini-harness local
```

打开 Mini Harness Web UI，在输入框下方明确选择本机桌面 Worker。按以下顺序逐条发送任务。每次状态查询只返回第一行。

| 操作 | 可复制的任务 |
| --- | --- |
| 查状态 | 在本机桌面 Worker 执行 `/usr/sbin/scutil --nc status D9C4DC01-0CB0-426E-9E9C-721F3B396066`，只报告第一行。 |
| 发起连接 | 在本机桌面 Worker 执行 `/usr/sbin/scutil --nc start D9C4DC01-0CB0-426E-9E9C-721F3B396066` 一次，然后查询并报告 VPN 状态。发起连接后结束本轮，由我处理登录。 |
| 核对登录结果 | 我已完成 AnyConnect 登录。请在本机桌面 Worker 查询同一条 VPN 的状态，只报告第一行。 |
| 断开 | 在本机桌面 Worker 执行 `/usr/sbin/scutil --nc stop D9C4DC01-0CB0-426E-9E9C-721F3B396066` 一次，然后查询并报告 VPN 状态。 |

如果 `scutil` 只能查状态，连接或断开任务可以让桌面 Worker 用 `harness computer` 在 AnyConnect 界面点击对应按钮。界面操作需要为启动 Worker 的应用授予 macOS 屏幕录制与辅助功能权限。 [Mini Harness 界面操作说明](../doc/workers.md#computer-cli)

## 可选的快捷指令入口

这台 Mac 上的 AnyConnect 安装包包含 VPN 启停动作。在 Mac 的「快捷指令」中搜索 AnyConnect。如果能选到 `Start VPN` 和 `Stop VPN`，分别建成 `AnyConnect Start` 和 `AnyConnect Stop`，先在快捷指令应用里跑一次，再执行下面的命令。每次执行后都用第 1 步的 `scutil` 核对 VPN 状态。若 Mac 上没有显示这些动作，沿用前面的终端和桌面界面流程。 [Cisco 移动版快捷指令说明](https://www.cisco.com/c/en/us/td/docs/security/vpn_client/anyconnect/anyconnect410/administration/guide/b-anyconnect-admin-guide-4-10/b_AnyConnect_Administrator_Guide_4-4_chapter_01101.pdf) · [Apple 快捷指令命令行说明](https://support.apple.com/en-mo/guide/shortcuts-mac/-apd455c82f02/mac)

```bash
/usr/bin/shortcuts run 'AnyConnect Start'
```

```bash
/usr/bin/shortcuts run 'AnyConnect Stop'
```
