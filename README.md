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

`AdbForwardAdmin.exe` 只在本机运行。点击“更新服务端”时，它会通过 SSH 上传服务端压缩包中的四个文件，不会把管理端程序上传到服务器。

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
4. 点击“刷新状态”检查服务；可单台或批量开启、关闭。
5. 双击服务器查看服务日志。
6. 点击“使用中”人数，查看端口、用户、计算机和设备信息。
7. 将 `adb-team-server.zip` 放在管理端同目录；顶部“更新服务端”更新全部服务器，表格每行的“更新”只更新对应服务器。
8. 如果远端找不到服务，管理端会打开服务器目录浏览器；可进入文件夹、返回主目录或根目录、刷新、新建文件夹并选择当前目录，确认后自动上传四个服务端文件并启动服务。
9. 顶部“全开自启/全关自启”可批量管理开机自启动，表格“自启”列可单独开启或关闭某台服务器。开启自启时原本停止的服务会立即启动；关闭自启不会停止当前运行的服务。服务器优先使用 systemd 用户服务与 linger，不支持时自动降级为 `crontab @reboot`。

服务状态表直接以 IP 地址标识服务器，不重复显示服务器名称；所有列均可拖动表头边界调整宽度。

编辑服务器时，只有地址、账号、端口或服务目录发生变化才重置当前行状态，其他服务器状态保持不变。管理员端支持记住登录凭据、自动登录，以及关闭时在“最小化到托盘”和“退出”之间选择。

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
git tag v1.1.35
git push origin v1.1.35
```

GitHub Actions 会自动运行测试、构建两个 EXE 和服务端压缩包、生成 `update.json` 并创建 Release。

构建完成后，把同一版本同步到 Gitee 更新分支：

```powershell
python publish_gitee_assets.py --version 1.1.35 --dist dist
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
