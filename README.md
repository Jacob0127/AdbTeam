# ADB Team

ADB Team 是一个面向小团队的 Android 调试工具。它把连接在 Windows 电脑上的 Android 设备，通过 SSH 安全转发到 Linux 服务器，让团队成员可以直接在服务器上执行 `adb` 命令。

## 为什么做

手机通常插在开发者自己的 Windows 电脑上，而构建、刷机或测试脚本运行在 Linux 服务器上。把 ADB 管理端口直接开放到公网存在安全风险，因此项目使用 SSH `direct-tcpip` 转发，并让服务器上的 ADB 端口只监听 `127.0.0.1`。

团队多人使用时，每位成员会自动获得独立端口，避免互相覆盖连接。

## 技术组成

- Python 3.10+
- PyQt6 6.10 桌面界面
- Paramiko SSH 与 SFTP
- Python 标准库 HTTP、Socket 和多线程
- PyInstaller 打包 Windows 单文件程序
- GitHub Actions 自动测试、构建和发布

## 工作方式

```text
Android 设备
    │ USB / ADB
Windows：AdbForwardTeam.exe
    │ SSH 加密连接
Linux：team_server.py（仅监听 127.0.0.1）
    │ 动态分配 5030、5031 等端口
服务器上的 adb 命令
```

## 程序说明

| 文件 | 用途 |
|---|---|
| `AdbForwardTeam.exe` | 普通成员使用的 Windows 客户端，负责连接服务器、选择端口和维持 ADB 转发；同一用户只运行一个实例 |
| `AdbForwardAdmin.exe` | 管理员在 Windows 本机使用的服务管理工具，可批量检查、开启和关闭远端服务；同一用户只运行一个实例 |
| `team_server.py` | 运行在 Linux 服务器上的转发服务，分配端口并转发 ADB 流量 |
| `team_service.py` | Linux 服务端后台管理脚本，支持启动、停止、重启和查看状态 |
| `ai_adb.py` | 服务器上的 ADB 命令助手，可核对用户、端口和设备后执行命令 |
| `team_config.py` | Windows 客户端配置、Windows 凭据加密和开机启动设置 |
| `team_link.py` | SSH 连接、HTTP 管理请求、ADB 通道和远端文件更新 |
| `team_update.py` | GitHub Release 更新检查、校验和自动替换 |
| `team_auto_update.py` | 两程序共用的每日窗口、推迟/失败状态与单次 QTimer 调度 |
| `team_reconnect.py` | 意外断联后的单 QTimer、有界退避与取消控制 |
| `team_server_update.py` | 从公开 Gitee/GitHub 发布源解析、下载并校验服务端包；核对管理端“远端最新服务版本”；可选命令行批量更新 |
| `theme.py` | 两个 Windows GUI 共用的 Fusion palette、可访问语义色 token、WCAG 对比度计算与运行期主题变化保护 |

`AdbForwardAdmin.exe` 只在本机运行。点击“更新服务端”时，它会把验证后的服务端压缩包通过 SSH 上传并替换服务器上的四个文件，不会把管理端程序上传到服务器。默认 `auto` 每次都只依据 Gitee 与 GitHub 的最新公开发布，即使管理端同目录已有 `adb-team-server.zip` 也会忽略，因此不需要事先准备 zip。本地包只供显式离线模式使用。

### Windows 深色系统兼容

客户端与管理端共用 `theme.py` 的品牌 palette。Windows 为深色时，Qt 原生 palette 的白色文字角色不再泄漏到浅色输入框、更新按钮、进度条、状态标签或原生子对话框；系统运行中切换深浅色时，`QStyleHints.colorSchemeChanged` 会重新应用品牌角色，无需重启。应用保留原有浅色品牌界面，普通文字目标不低于 4.5:1、必要图形不低于 3:1；禁用、错误、提示、悬停、按下和选择态均纳入自动断言。复现方法、修复前后对比度、原生/offscreen 截图与真实系统深色尚未现场切换的限制见 [THEME.md](THEME.md)。

## 环境要求

| 位置 | 要求 |
|---|---|
| Windows | Windows 10/11、ADB Platform-Tools |
| Linux 服务器 | SSH、Python 3.10+、ADB Platform-Tools |
| 网络 | Windows 能通过 SSH 登录服务器 |

## 部署服务器

从 Release 下载 `adb-team-server.zip`，上传并解压：

```bash
scp adb-team-server.zip dev@server:/tmp/
ssh dev@server
mkdir -p ~/adb-team
cd ~/adb-team
python3 -m zipfile -e /tmp/adb-team-server.zip .
python3 team_service.py start
python3 team_service.py status
```

常用服务命令：

```bash
python3 team_service.py start
python3 team_service.py status
python3 team_service.py stop
python3 team_service.py restart
```

服务不会因为空闲而自动关闭，只由管理员或命令行主动停止。日志和运行状态保存在服务目录的 `server.log`、`server.pid` 和 `server.json` 中。

默认管理端口为 `8000`，ADB 候选端口为 `5030,5031,5032,5033,5034,5035,5036,5038,5039,5040`。需要自定义时：

```bash
python3 team_server.py \
  --port 8000 \
  --ports 5030,5031,5032,5033,5034,5035,5036,5038,5039,5040 \
  --initial-capacity 3
```

## 使用管理端

1. 打开 `AdbForwardAdmin.exe`。
2. 首次使用时设置本机管理员账号和密码。
3. 添加服务器，填写地址、SSH 用户、密码或私钥路径。
4. 点击“刷新状态”通过 SSH 检查服务，并在后台强制重新核对 Gitee 与 GitHub 的服务端最新发布；可单台或批量开启、关闭。
5. 双击服务器查看服务日志。
6. 点击“使用中”人数，查看端口、用户、计算机和设备信息。
7. 顶部“更新服务端”更新全部服务器，表格每行的“更新”只更新对应服务器。默认 `auto` 会查询 Gitee 与 GitHub 的最新可校验发布，两源都成功时采用数值版本更高者（同版本优先 Gitee），只有一源可用时采用另一源；两源都失败就报错并保留旧服务，不会改用本机 zip。只有把管理端配置为 `server_update_source=local` 或 CLI 使用 `--source local` 时才离线使用本机 `adb-team-server.zip`。远端下载在管理端完成，不需要服务器具备外网访问能力。
8. 如果远端找不到服务，管理端会打开服务器目录浏览器；可进入文件夹、返回主目录或根目录、刷新、新建文件夹并选择当前目录，确认后自动上传四个服务端文件并启动服务。
9. 顶部“全开自启/全关自启”可批量管理开机自启动，表格“自启”列可单独开启或关闭某台服务器。开启自启时原本停止的服务会立即启动；关闭自启不会停止当前运行的服务。服务器优先使用 systemd 用户服务与 linger，不支持时自动降级为 `crontab @reboot`。

服务状态表直接以 IP 地址标识服务器，不重复显示服务器名称；所有列均可拖动表头边界调整宽度。管理端“服务版本”列显示的是 **SSH 读到的当前已安装版本** 与 **公开远端最新可校验服务版本** 的比较结果，不再以本地 zip、管理端 `APP_VERSION` 或曾经下载过的包充当“最新”。正常情况下启动后立即在后台核对，之后每 60 秒检查缓存是否到期，成功结果最多使用 5 分钟；点击“刷新状态”会绕过缓存强制重查。核对和下载校验都在守护线程中执行，不阻塞界面、服务器在线状态返回或 SSH 检查。

v1.1.38 起，管理端每次过期刷新仍请求两源元数据，但只有 source、version、size 或 SHA-256 变化、缺少摘要记录或用户强制刷新时才重新下载整包。缓存只记已验证的不可变摘要，不保存 zip、可执行内容、URL 或令牌；元数据失败也不会显示旧“最新”。

服务版本列的行为如下；鼠标悬停可看到已安装版本、采用的远端来源、两源各自结果或失败原因：

| 已安装与远端关系 | 服务版本列示例 | 颜色/含义 |
|---|---|---|
| 正在后台核对且当前缓存为空 | `v1.1.35 · 正在核对远端…` | 灰蓝；核对完成前绝不显示“最新” |
| 已安装等于远端最新 | `v1.1.39 · 最新` | 绿色；只有数值比较相等才标记“最新” |
| 已安装低于远端最新 | `v1.1.35 · 可更新至 v1.1.39` | 琥珀色；“可更新”指标只统计此类明确低于远端的服务器 |
| 已安装高于当前远端最新 | `v1.1.40 · 高于远端 v1.1.39` | 蓝色；明确提示领先，不标记“可更新”或“最新” |
| 两个远端来源都失败、尚未核对或缓存到期 | `v1.1.35 · 远端未知` | 橙色；提示远端未知/无法获取，不可误标“最新” |
| SSH 未上报或无法解析已安装版本 | `已装版本未上报 · 远端 v1.1.39` | 灰蓝；明确说明无法比较，不推断旧版可更新 |

“远端最新服务版本”由 `team_server_update.resolve_server_status()` 在后台同时核对 Gitee 与 GitHub 的最新可校验发布：每个来源都必须通过清单/API 的受信任地址、大小和 SHA-256 校验，下载到的真实 `adb-team-server.zip` 还必须通过 ZIP 结构、安全边界及包内 `team_service.py` 的 `RELEASE` 校验。两源都校验通过时取数值版本更高者，同版本固定优先 Gitee；单源失败采用另一源已校验结果；双源都失败则明确显示未知。状态检查使用独立的较短超时（元数据 8 秒、包 15 秒，两源并行），失败或过期不会沿用旧“最新”。该比较始终代表公开远端事实，`server_update_source` 的 `local`/`gitee`/`github`/`url` 配置只控制“更新服务端”选用哪个包，不会把本地旧包或旧缓存带入状态列。

编辑服务器时，只有地址、账号、端口或服务目录发生变化才重置当前行状态，其他服务器状态保持不变。管理员端支持记住登录凭据、自动登录，以及关闭时在“最小化到托盘”和“退出”之间选择。

### 服务端直接从发布源更新

发布源固定为公开仓库 `Jacob0127/AdbTeam`（Gitee 使用同名仓库的 `release-assets` 分支）。管理端先获取并验证 `adb-team-server.zip`，确认框会显示来源、版本、地址和 SHA-256；确认后再通过 SSH 更新服务器。服务端不需要安装更新器或访问 Gitee/GitHub，只需要原有的 SSH。

`%USERPROFILE%\.adb-team\admin-settings.json` 的 `options.server_update_source` 控制管理端更新源：

| 值 | 行为 |
|---|---|
| `auto`（默认） | 忽略本地 zip，查询 Gitee 与 GitHub 的最新公开发布；两源均可用时选数值版本更高者，同版本优先 Gitee；一源失败时使用另一源；两源均失败则报错，保留旧服务。服务状态列始终独立核对两源，不受本配置值污染 |
| `local` | 显式离线模式，只使用管理端 EXE 同目录、`dist` 目录或当前目录 `dist` 下的 `adb-team-server.zip`，并校验四个文件、ZIP 完整性和 `RELEASE` |
| `gitee` | 忽略本地包，从 `https://gitee.com/jacob0127/AdbTeam/raw/release-assets/` 获取 |
| `github` | 忽略本地包，从 GitHub 最新 Release 获取 |
| `url` | 使用 `server_update_url` 指定的 Gitee/GitHub HTTPS 直链，必须同时配置 64 位 `server_update_sha256` |

例如强制从 Gitee 更新：

```json
{
  "options": {
    "close_action": "ask",
    "server_update_source": "gitee",
    "server_update_url": "",
    "server_update_sha256": "",
    "server_update_version": ""
  }
}
```

指定一个已公开的 Gitee/GitHub 地址时，`url` 必须以 `/adb-team-server.zip` 结尾，`sha256` 必须从可信发布说明获得。`server_update_version`（或 CLI `--version`）可填期望版本（如 `1.1.39`）；填写后会同时核对所选更新源版本和压缩包内 `team_service.py` 的 `RELEASE`，任何不一致都会中止更新。

也可以用源码命令行完成同样的流程。以下命令只下载并校验，不连接服务器：

```powershell
python team_server_update.py --source auto
python team_server_update.py --source gitee --output dist\adb-team-server.zip
python team_server_update.py --source local --version 1.1.39
```

加上 `--apply` 会读取 `~/.adb-team/admin.json` 并用 SSH 更新其中的服务器；`--server` 可按名称或主机地址筛选，可重复：

```powershell
python team_server_update.py --source auto --apply
python team_server_update.py --source github --apply --server 10.0.0.12
python team_server_update.py --source local --apply
python team_server_update.py --source url --url https://gitee.com/OWNER/REPO/raw/main/adb-team-server.zip --sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef --apply
```

`--source auto`（默认）不会读取当前目录的 `adb-team-server.zip`；要离线使用本机包必须显式传入 `--source local`。此时会从当前目录、`dist`、源码旁 `dist` 或 Python 可执行文件同目录查找并校验本地包。说明：远端 `auto` 按数字分段比较版本（如 `1.1.10` 高于 `1.1.9`），完全同版本时固定优先 Gitee；远端全部失败时退出码为 1，不生成输出包，也不做本地回退。

GitHub/Gitee API 的匿名额度不足或需要私有仓库权限时，可分别设置环境变量 `GITHUB_TOKEN`（或 `GH_TOKEN`）和 `GITEE_TOKEN`。令牌只放在 API 请求头中，不写入配置、URL 或日志，也不会随服务端压缩包上传。

服务端更新的完整性保障：

- 只接受固定仓库地址，或用户明确提供 SHA-256 的 Gitee/GitHub HTTPS 直链；只跟随 Gitee 内容 CDN 和 GitHub Release 资产 CDN 的 HTTPS 重定向，拒绝降级到 HTTP、带账号密码的地址及跨源跳转。
- 普通 `auto` 同时解析两个远端的最新可校验发布：只有两源的最新发布都携带受信任来源、大小和 SHA-256（或符合已发布版本的旧清单校验规则）才参与比较；数值版本更高者胜出，完全相同的数值版本固定选择 Gitee。单源损坏或不可达时使用另一源；两源都失败即报错，绝不静默采用本地旧包。
- 发布清单 `update.json` 从 v1.1.36 起包含 `server_package.url`、`sha256` 和 `size`。对于已经发布的 v1.1.35，Gitee 用公开 Contents API 的内容计算摘要并与 raw 下载交叉校验；GitHub 使用 API 的 `digest`，API 匿名额度耗尽时使用已核实的 v1.1.35 固定摘要。没有可信摘要的旧版本或未知响应不会更新。
- 下载后的包必须通过 ZIP CRC、路径/重复条目/文件集合检查；包内 `RELEASE` 必须有效且与更新源版本一致；用户指定的期望版本还会在解析和落盘前核对。任何下载、摘要、版本或 SSH 更新失败都会保留旧服务文件。
- 元数据默认 20 秒超时，压缩包默认 60 秒；可用 `--metadata-timeout`、`--download-timeout` 调整。压缩包下载上限 20 MiB，清单/API 响应也有独立上限，并核对 `Content-Length`、实际大小、SHA-256、ZIP CRC、四个固定文件名和解压后 100 MiB 上限。拒绝重复条目、绝对路径、`..`、NUL 和加密条目。
- 下载先写入临时 `.part`，完成上述校验并从 `team_service.py` 提取 `RELEASE` 后才替换临时目标；来源版本、GitHub 标签或用户期望版本不一致即失败。临时文件在完成后清理。
- 远端替换前使用服务目录中的 `.adb-team-update.lock` 独占锁，另一个更新进程会直接失败。旧文件先复制到唯一备份目录，再逐文件 `os.replace`；停止、替换或新服务启动/健康检查失败时恢复旧文件并重新启动旧服务。更新期间正在运行的转发会短暂中断。

排障时先看确认框或服务版本工具提示显示的来源和版本：`无法连接 Gitee/GitHub` 通常是管理端机器的 DNS、代理或 TLS 证书问题；`HTTP 403` 通常是 GitHub 匿名 API 限额，设置 `GITHUB_TOKEN` 后重试；`SHA-256/大小校验失败` 表示响应不完整或发布文件发生变化，旧服务不会被覆盖；`已有另一个服务端更新正在进行` 表示同一服务目录已有更新进程。两个远端来源都失败时，服务版本列显示“远端未知”，不会把已安装的 v1.1.35、管理端版本或本地旧 zip 标成“最新”。应用清单缺失 `server_package` 时，需要先运行新版发布脚本，或改用当前已发布的 v1.1.39。失败后用 `python3 team_service.py status` 检查服务；保留的 `.adb-team-backup-*` 目录就是更新前文件。

基线代码行号、修复设计及本机验证记录见 `REMOTE_SERVER_UPDATE.md`。

## 使用客户端

1. 打开 `AdbForwardTeam.exe`。
2. 点击“+”新增服务器并保存连接信息。
3. 登录后点击“自动分配”，或选择空闲端口。
4. 在 Linux 服务器执行客户端显示的 ADB 命令。

例如端口分配为 `5030`：

```bash
adb -H 127.0.0.1 -P 5030 devices -l
adb -H 127.0.0.1 -P 5030 shell getprop ro.product.model
```

客户端可关闭到系统托盘继续运行。右键托盘图标可以：

- 切换服务器，并自动分配空闲端口。
- 打开设置。
- 检查更新。
- 打开日志目录。
- 退出程序。

### 使用 ADB 助手

多人共用一个 SSH 账号时，建议同时指定用户名和端口：

```bash
python3 ai_adb.py --user alice --port 5030 devices -l
python3 ai_adb.py --user alice --port 5030 shell getprop ro.build.version.release
```

## 配置与日志

Windows 配置位于 `%USERPROFILE%\.adb-team`：

| 文件 | 内容 |
|---|---|
| `client.json` | 普通客户端服务器配置 |
| `admin.json` | 管理端服务器配置 |
| `admin-auth.json` | 管理端本机登录密码哈希 |
| `admin-login.json` | 管理端记住的登录信息 |
| `admin-settings.json` | 管理端关闭行为、服务更新源和自动更新倒计时 |
| `auto-update-team.json` | 客户端最近一次自动检查日期、推迟日期、结果和结果版本 |
| `auto-update-admin.json` | 管理端最近一次自动检查日期、推迟日期、结果和结果版本 |
| `logs/client.log` | 客户端滚动运行日志 |
| `logs/client-crash.log` | 客户端原生崩溃日志 |

保存的 SSH 密码和管理端“记住密码”使用 Windows DPAPI 加密，只能由当前 Windows 用户解密；管理员账号本身的校验密码只保存加盐哈希。

客户端日志达到 2 MB 自动轮转，并保留 5 份历史日志。更新检查、更新源选择、分片下载、SHA-256 校验、解压和替换启动都会写入 `client.log`。替换阶段还会写入 `client-update.log`，管理端对应写入 `admin-update.log`。无法定位问题时，请提供 `client.log`、`client.log.1`、`client-crash.log` 和 `client-update.log`。

## 自动更新

客户端和管理端共用 team_auto_update.py 的本地日历状态与 UpdateCoordinator 流程。自动检查只沿用现有 Gitee 优先、GitHub 回退及 SHA-256/发布版本校验；不会把本地 zip 或客户端版本当成远端新版本，只有数值版本高于当前 APP_VERSION 才弹出提示。状态机、取消矩阵和资源约束详见 [AUTO_UPDATE_RECONNECT.md](AUTO_UPDATE_RECONNECT.md)。

### 每日窗口、补检与推迟

- 默认窗口是电脑本地时间“02:00 <= 当前时间 < 04:00”，每个程序每天最多发起一次自动远端检查。正常只保留一个单次 QTimer：一个 02:00 唤醒，之后直接计算到次日 02:00 的毫秒数，不在窗口内轮询，也不按“上次检查 + 24 小时”漂移。
- 在窗口内启动、登录后启动或从睡眠恢复且当天没有完成检查/推迟时，立即补检一次；若恢复时已经 04:00 或更晚，不追补，只安排次日 02:00。睡眠把时点从 02:00 推到 02:30 时按期补检，推到 05:00 时记为错过。跨日/时区变化后按新的本地日历重新计算，未来检查日期不会造成当天重复。
- 弹窗写明新版本和发布说明，主按钮为“立即更新”，次按钮为“明天再提醒”。默认倒计时 60 秒，允许 15–300 秒。客户端可在“设置 → 自动更新倒计时”修改；管理端在 admin-settings.json 的 options.update_countdown_seconds 修改，非法值回退为 60 秒，越界值夹到 15/300。两个按钮都没有默认按钮/回车触发语义。
- 关闭弹窗标题栏或按 Esc 只是没有选择：窗口隐藏后停止每 250 ms 的界面刷新，但保留一个到绝对截止时间的单次 deadline QTimer；再次打开或手动“检查更新”会取消原截止时间并重置为当前配置。截止时与点击“立即更新”完全走同一个下载、SHA-256 校验、替换和重启流程。
- 选择“明天再提醒”只记录次日日期和 deferred 结果，当天不再提醒；次日进入窗口才重新检查。若用户在此期间手动完成更新，新进程按新 APP_VERSION 比较，不会提示旧版本；如果新进程当天已装过，installed 状态也会把下次唤醒放到次日。
- 自动检查、下载、校验或启动替换失败只显示一次明确错误并记录 check_failed/update_failed、推迟到次日，期间不循环。手动“检查更新”始终可用；一次手动检查的结果也会占用当天的自动检查名额，避免手动操作后同一窗口再次弹窗。已有弹窗/下载/安装、退出或正在自动检查时不会并发启动第二个检查或安装。
- 状态文件每个应用独立，字段只有 schema、checked_date、defer_until、last_result、last_version。只在检查开始和有意义的结果/推迟/安装时原子写入，不保存倒计时秒数或高频进度。旧 schema、损坏 JSON、无效日期会丢弃无效字段并安全回到默认值。
- 更新成功后更新器替换 EXE、等待旧进程退出并启动新版本；新进程按正常界面/既有后台启动参数运行。更新开始前会先停止计数、取消每日唤醒和客户端重连调度。

### 服务更新后的自动重连

客户端原本已登录并持有转发租约时，以下意外中断会恢复原会话：SSH/控制通道关闭或网络中断、管理接口暂时不可用、服务端停止/更新/重启。仅仅登录失败、尚未建立转发、用户主动“断开转发”、退出登录/退出程序、切换服务器、删除配置、修改该服务器的地址/凭据/私钥、或端口被同事强制接管，都不会被后台复活。恢复期间主界面的“取消自动重连”和托盘同名操作也可立即取消；达到上限后显示“手动重连”，用户手动点击后才重新开始。

- 重试由每个客户端进程唯一的单次 ReconnectScheduler.timer 驱动，不在失败的工作线程里 sleep，也不为每个会话创建常驻重连线程。正常稳定时该 timer 停止；尝试正在进行时也停止计时，直到线程报告结果才安排下一次。多个服务器共享同一个 timer，按最早到期者唤醒。
- 名义退避为 3、6、12、24、30、30 秒，指数到 30 秒封顶，并加 ±15% 的轻微抖动且结果不超过 30 秒；最多 6 次。第六次仍失败就清空状态并停止，后续无后台消耗。服务通常在更新后数秒恢复，因此第一次约 2.55–3.45 秒的尝试最关键；全部退避加上每次网络超时约为 90–112 秒，超时取决于不可达的服务/网络。
- 界面和托盘依次显示“正在等待重连（第 n/6 次，约 x 秒后）”“正在自动重连（第 n/6 次）”，成功后显示“已自动重连，当前端口 X”。日志只记录重试开始/到期/结果/取消，不反复弹窗。
- 若服务端仍保留原会话，复用现有私有恢复凭据并恢复同一用户、原端口。服务进程重启会清空内存恢复凭据，客户端随后按原协议做普通非强制绑定：原端口空闲时继续用原端口；原端口已被其他人占用时才让端口池重新分配空闲端口。普通绑定不会覆盖别人的租约，两次单击/重复唤醒也不会创建并存连接。
- 故障时先看 logs/client.log 的“开始自动重连调度/触发自动重连尝试/已自动重连/停止自动重连”。若连续失败，检查 SSH 服务、python3 team_service.py status、管理端口及服务器日志；若原端口由别人占用，客户端会自动换端口，再到界面复制新 ADB 命令即可。

### 发布流程

1. 修改 `version.py` 中的 `APP_VERSION`，并在 `release_notes.json` 用相同的版本键写入清晰、面向用户的更新说明；同时在 `release_notes.py` 的已审核 SHA-256 登记中加入该版本的 64 位小写摘要。没有说明、摘要转录错误、通用占位文字或复用 `release_history.json` 中任一已发布旧说明时，发布流程必须中止。
2. 提交代码。
3. 创建与版本一致的标签并推送：

```text
git tag v1.1.40
git push origin v1.1.40
```

GitHub Actions 会先核对标签、`APP_VERSION` 和该版本的必填更新说明，再运行测试、构建两个 EXE 和服务端压缩包、生成 `update.json` 并创建 Release。`release_notes.json` 是更新说明的唯一来源：`release_manifest.py` 把原文写入 `update.json` 的 `notes`，`gh release create --notes` 把同一原文写入 GitHub Release 描述，旧版程序更新弹窗读取并显示 `notes`。`release_manifest.py` 还会把 `adb-team-server.zip` 的地址、大小和 SHA-256 写入 `server_package`，供管理端直接校验下载。

构建完成后，把同一版本同步到 Gitee 更新分支；`publish_gitee_assets.py` 同样会写入服务端包校验信息：

```powershell
python publish_gitee_assets.py --version 1.1.40 --dist dist
```

`publish_gitee_assets.py` 在创建临时仓库、分片或推送之前从同一个 `release_notes.json` 读取该版本原文并写入 Gitee `release-assets` 上的 `update.json`；缺少说明、占位说明，或 `--notes` 与仓库元数据不一致都会失败。**Gitee 当前发布机制没有 formal Release 正文，也不调用 Gitee Releases API**：它只更新 `release-assets` 分支上的 `update.json` 和资产分片，因此不存在需要同步的 Gitee 正式 Release 描述；提供给程序的 Gitee 用户说明就是 `update.json.notes`，必须保存上面的完整原文。程序端的 `team_update.normalize_manifest()` 也拒绝空 `notes` 和超长说明，不再用“包含稳定性与体验改进”兜底，因此任一发布通道都不能弹出缺少明确内容的更新提示。发布者为新版本补写更新说明是每条发布分支的必需步骤；只改 `version.py`、只打标签或手工跳过脚本均不能通过门禁。

发布后还必须核验实际对外内容，不能只检查本地构建文件。GitHub Actions 在 `gh release create` 之后读取该 Release 的实际描述与附件 `update.json`，立即核验 GitHub 描述和 GitHub 完整清单；该自动步骤只覆盖 GitHub 通道，不能代替 Gitee 完成后的最终双通道签收。Gitee 推送完成后，必须执行 `verify_release_notes.py` 的最终核验：不带显式 `--require-*` 参数时默认同时要求 GitHub Release 描述、完整 GitHub `update.json` 和完整 Gitee `update.json`；最终交付命令也显式列出三个要求。清单必须含两端 EXE 与服务包的权威 URL、正整数大小、64 位小写 SHA-256、Gitee 压缩包成员/大小/摘要、连续分片与大小合计，并核对两源原始资产摘要/大小一致。缺任一通道、空或 notes-only 清单、字段缺失、URL/摘要漂移或渠道不可达都失败，不能跳过，也不能为通过而改权威说明：

```powershell
gh release view v1.1.40 --repo Jacob0127/AdbTeam --json tagName,body,isDraft,isPrerelease > release.json
gh release download v1.1.40 --repo Jacob0127/AdbTeam --pattern update.json --clobber
python verify_release_notes.py --version 1.1.40 --require-github-release --require-github-manifest --require-gitee-manifest --github-release-json release.json --manifest update.json --remote-manifest-url https://gitee.com/jacob0127/AdbTeam/raw/release-assets/update.json
```

缺少任一通道、版本号不一致、正文为空或与仓库说明不同都会使核验失败。发布渠道不可达也必须如实报告为阻塞，不能跳过核验或把推送成功当作最终验收。

## 轻量化与资源边界

v1.1.38 保留全部自动更新、重连和安全/转发语义，同时做有测量的轻量化：没有 live control 时 Worker 不再空 tick，阻塞等待下一次 3 秒状态刷新，命令与取消立即唤醒；端口池和管理监听按最近截止时间/事件等待，不再固定高频轮询；管理端状态过期只刷新元数据并复用没有变化的已验证摘要，强制刷新仍完整下载校验；独立 EXE 只裁剪未使用的 QtPdf DLL 与 PDF image-format 插件，保留 `opengl32sw.dll` 等平台后备。没有新增常驻线程；服务端为事件唤醒增加两对回环 UDP socket 的固定句柄成本。整进程 CPU 在低于 Windows 计时脉冲或受桌面注入影响时不会伪报精确收益，完整前后数字、范围、限制、暂缓项与复现方法见 [LIGHTWEIGHT_AB.md](LIGHTWEIGHT_AB.md)。

## 开发与构建

安装依赖：

```powershell
python -m pip install -r requirements-team.txt
```

运行源码：

```powershell
python team_client.py
python team_admin.py
```

运行测试：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python test_team.py
```

构建 Windows 程序：

```powershell
python -m PyInstaller --noconfirm AdbForwardTeam.spec
python -m PyInstaller --noconfirm AdbForwardAdmin.spec
```

生成服务端压缩包：

```powershell
python -m zipfile -c dist\adb-team-server.zip team_server.py team_service.py ai_adb.py README.md
```

PyInstaller 生成的 EXE 和 ZIP 容器不保证逐字节可复现；独立重建只需通过结构、裁剪、隔离自测和打包测试，不能把重建哈希当成历史已交付哈希。`delivered_artifacts.json` 固定记录当前候选三个交付文件的大小与 SHA-256，普通测试只核对清单格式、说明证据转录和正常重建行为。若要在交付前严格核对“实际磁盘文件就是清单声明的交付字节”，显式启用严格模式；缺文件、大小或任一 SHA-256 不同都会失败而不是跳过：

```powershell
$env:ADB_VERIFY_DELIVERED_ARTIFACTS = "delivered"
python test_release_notes.py
Remove-Item Env:ADB_VERIFY_DELIVERED_ARTIFACTS
```

环境变量接受 `0`/`independent`（普通独立重建）或 `1`/`delivered`/`strict`（严格交付字节核验），其他值失败。新版本正式重建交付时必须在获授权发布前更新该清单和证据转录。

信任边界：`delivered_artifacts.json` 是未签名、无 MAC 的受审查 Git blob，并不以密码学方式自证可信；严格模式只证明本地文件与这份声明精确一致，不是供应链签名或发布者身份认证。可信根是经评审/授权的 Git 提交和外部独立记录的 SHA-256。若某人同时改交付清单、证据转录与本地产物并使三者一致，本地校验器可能接受这组一致的新值；协作者必须核对受保护提交及外部哈希，不能把清单的自我一致性当成防篡改证明。

## 安全说明

- 管理端口和 ADB 端口只监听服务器 `127.0.0.1`。
- Windows 与服务器之间使用 SSH 加密连接。
- 管理员端和客户端不会上传个人配置、SSH 密钥或日志。
- 本项目面向受信任团队，不提供服务器账号之间的细粒度权限隔离。
- 仓库目前未声明开源许可证；对外发布前需要补充合适的 `LICENSE`。
