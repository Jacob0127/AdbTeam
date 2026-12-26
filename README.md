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
| `team_server_update.py` | 从公开 Gitee/GitHub 发布源解析、下载并校验服务端包；核对管理端“远端最新服务版本”；可选命令行批量更新 |

`AdbForwardAdmin.exe` 只在本机运行。点击“更新服务端”时，它会把验证后的服务端压缩包通过 SSH 上传并替换服务器上的四个文件，不会把管理端程序上传到服务器。默认 `auto` 每次都只依据 Gitee 与 GitHub 的最新公开发布，即使管理端同目录已有 `adb-team-server.zip` 也会忽略，因此不需要事先准备 zip。本地包只供显式离线模式使用。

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

服务版本列的行为如下；鼠标悬停可看到已安装版本、采用的远端来源、两源各自结果或失败原因：

| 已安装与远端关系 | 服务版本列示例 | 颜色/含义 |
|---|---|---|
| 正在后台核对且当前缓存为空 | `v1.1.35 · 正在核对远端…` | 灰蓝；核对完成前绝不显示“最新” |
| 已安装等于远端最新 | `v1.1.37 · 最新` | 绿色；只有数值比较相等才标记“最新” |
| 已安装低于远端最新 | `v1.1.35 · 可更新至 v1.1.37` | 琥珀色；“可更新”指标只统计此类明确低于远端的服务器 |
| 已安装高于当前远端最新 | `v1.1.38 · 高于远端 v1.1.37` | 蓝色；明确提示领先，不标记“可更新”或“最新” |
| 两个远端来源都失败、尚未核对或缓存到期 | `v1.1.35 · 远端未知` | 橙色；提示远端未知/无法获取，不可误标“最新” |
| SSH 未上报或无法解析已安装版本 | `已装版本未上报 · 远端 v1.1.37` | 灰蓝；明确说明无法比较，不推断旧版可更新 |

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

指定一个已公开的 Gitee/GitHub 地址时，`url` 必须以 `/adb-team-server.zip` 结尾，`sha256` 必须从可信发布说明获得。`server_update_version`（或 CLI `--version`）可填期望版本（如 `1.1.37`）；填写后会同时核对所选更新源版本和压缩包内 `team_service.py` 的 `RELEASE`，任何不一致都会中止更新。

也可以用源码命令行完成同样的流程。以下命令只下载并校验，不连接服务器：

```powershell
python team_server_update.py --source auto
python team_server_update.py --source gitee --output dist\adb-team-server.zip
python team_server_update.py --source local --version 1.1.37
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

排障时先看确认框或服务版本工具提示显示的来源和版本：`无法连接 Gitee/GitHub` 通常是管理端机器的 DNS、代理或 TLS 证书问题；`HTTP 403` 通常是 GitHub 匿名 API 限额，设置 `GITHUB_TOKEN` 后重试；`SHA-256/大小校验失败` 表示响应不完整或发布文件发生变化，旧服务不会被覆盖；`已有另一个服务端更新正在进行` 表示同一服务目录已有更新进程。两个远端来源都失败时，服务版本列显示“远端未知”，不会把已安装的 v1.1.35、管理端版本或本地旧 zip 标成“最新”。应用清单缺失 `server_package` 时，需要先运行新版发布脚本，或改用当前已发布的 v1.1.37。失败后用 `python3 team_service.py status` 检查服务；保留的 `.adb-team-backup-*` 目录就是更新前文件。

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
| `admin-settings.json` | 管理端关闭行为 |
| `logs/client.log` | 客户端滚动运行日志 |
| `logs/client-crash.log` | 客户端原生崩溃日志 |

保存的 SSH 密码和管理端“记住密码”使用 Windows DPAPI 加密，只能由当前 Windows 用户解密；管理员账号本身的校验密码只保存加盐哈希。

客户端日志达到 2 MB 自动轮转，并保留 5 份历史日志。更新检查、更新源选择、分片下载、SHA-256 校验、解压和替换启动都会写入 `client.log`。替换阶段还会写入 `client-update.log`，管理端对应写入 `admin-update.log`。无法定位问题时，请提供 `client.log`、`client.log.1`、`client-crash.log` 和 `client-update.log`。

## 自动更新

两个 Windows 程序优先从 Gitee 更新镜像检查新版本，镜像不可用时自动回退 GitHub Releases。用户确认后，程序会下载、验证 SHA-256、替换自身并重启。

发布流程：

1. 修改 `version.py` 中的 `APP_VERSION`。
2. 提交代码。
3. 创建与版本一致的标签并推送：

```text
git tag v1.1.37
git push origin v1.1.37
```

GitHub Actions 会自动运行测试、构建两个 EXE 和服务端压缩包、生成 `update.json` 并创建 Release。`release_manifest.py` 会把 `adb-team-server.zip` 的地址、大小和 SHA-256 写入 `server_package`，供管理端直接校验下载。

构建完成后，把同一版本同步到 Gitee 更新分支；`publish_gitee_assets.py` 同样会写入服务端包校验信息：

```powershell
python publish_gitee_assets.py --version 1.1.37 --dist dist
```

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

## 安全说明

- 管理端口和 ADB 端口只监听服务器 `127.0.0.1`。
- Windows 与服务器之间使用 SSH 加密连接。
- 管理员端和客户端不会上传个人配置、SSH 密钥或日志。
- 本项目面向受信任团队，不提供服务器账号之间的细粒度权限隔离。
- 仓库目前未声明开源许可证；对外发布前需要补充合适的 `LICENSE`。
