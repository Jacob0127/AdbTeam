# ADB Team · 多人设备转发

把 Windows 电脑上的 Android 设备转发给 Linux 服务器上的 ADB 客户端。每位同事选择一个服务器端口，最多 10 人同时使用。登录后能看到端口、占用人、计算机和在线设备。可以自动分配、指定空闲端口，也可以确认后强制接管。

**第一次使用先做三件事**

1. 管理员把 `dist/adb-team-server.zip` 上传到 Linux，按[服务端部署](#server)启动服务，把登录所需信息交给团队。
2. 每位同事在 Windows 打开 `dist/AdbForwardTeam.exe`，按[客户端操作](#client)登录，选一个空闲端口。
3. 在同一台 Linux 服务器上粘贴客户端生成的命令。假如分到 5030，执行 `adb -H 127.0.0.1 -P 5030 devices -l`。同事分到 5031 就用 5031。

| 你要做的事 | 阅读位置 |
|---|---|
| 确认当前成果与剩余工作 | [交付与验收清单](#todo) |
| 服务器首次部署、重启、修改端口 | [管理员操作](#server) |
| 登录、使用端口、接管、断开 | [Windows 客户端](#client) |
| 查设备、执行命令、让 AI 使用指定设备 | [Linux 调试](#adb) |
| 交给其他 AI 继续部署、调试或开发 | [可复制的提示词](#prompts) |
| 启动失败、设备不见、端口占用 | [排障](#help) |
| 重新测试、打包和维护 | [开发说明](#dev) |

## GitHub 源码与发布包

仓库只包含源码、依赖清单、测试、图标、说明和 Git 忽略规则。从 GitHub 下载源码的用户可按第 7 节构建客户端，也可直接上传 team_server.py 和 ai_adb.py 到服务器。

维护者发布版本时，将 dist 目录内的 AdbForwardTeam.exe 和 adb-team-server.zip 作为 GitHub Releases 附件上传。请勿上传个人配置、SSH 密钥或团队口令。

<a id="todo"></a>
## 1. 已完成和还需要做的事

| 状态 | 工作 | 怎么确认 |
|---|---|---|
| 已实现 | 10 个端口、显示使用人、任选空闲或自动分配、二次确认后接管 | 客户端登录后每 3 秒更新一次列表 |
| 已实现 | 断线恢复、心跳回收、拒绝过期接管、识别外部占用 | 服务端只断开自己管理的连接，不结束其他程序 |
| 本机已测 | 10 个独立 SSH 客户端并发、接管并断开旧数据流、其余 9 条继续通信、拒绝旧连接抢回 | `test_team.py` 使用临时端口、内存 SSH 服务和测试数据流 |
| 本机已测 | 真实 `adb devices` 通过 SSH 转发返回设备列表 | 测试时本机没有在线 Android 设备，未验证真机 shell、安装或日志 |
| **管理员待做** | 在目标 Linux 服务器启动新版、检查 10 个端口可用、核对 SSH 转发权限 | 见第 2 节。当前交付不包含对公司服务器的远程改动 |
| **两位同事待做** | 在两台 Windows 电脑各连接一台已授权真机，验证不同端口、接管、网络恢复 | 按第 5 节逐条验收 |
| 团队按需决定 | 是否长期托管服务、统一 ADB 版本、限制谁可以强制转发 | 当前持有团队口令并可登录的成员都可以接管。需要分级授权时另行开发 |

<a id="server"></a>
## 2. 管理员在 Linux 服务器部署

### 2.1 先准备环境

- 服务器需要 Python 3、可用的 SSH 服务和 Linux 版 Android SDK Platform-Tools。服务端脚本仅使用标准库，按 Python 3.6 语法编写。建议用受维护的 Python 3 版本。
- Windows 能 SSH 登录该服务器，SSH 服务允许客户端访问服务器本机的管理端口。使用 SSH 的 `direct-tcpip` 通道，若有限制，管理员检查 `AllowTcpForwarding local` 或 `yes`，以及 `PermitOpen`、账号或密钥上的限制。
- 电脑到服务器只需现有 SSH 入口，默认 TCP 22。**不要在公网开放 8000、5030–5040，也不用打开 GatewayPorts。** 这些端口只监听服务器 `127.0.0.1`。
- 默认 10 个调试端口为 `5030 5031 5032 5033 5034 5035 5036 5038 5039 5040`。跳过系统 ADB 常用的 5037。管理端口为 8000。
- 先确认服务器上已有业务没有使用这些端口。遇到冲突，优先选择其他端口，不要直接停止现有进程。

```bash
python3 --version
adb version
ss -ltn | grep -E ':(8000|503[0-9]|5040)([[:space:]]|$)' || true
```

`adb version` 找不到时，请按团队的软件安装流程准备 Linux 版 platform-tools 并加入 PATH。两端尽量统一 `adb version` 输出中的协议版本和构建版本。不要把 Windows 的 adb.exe 拷到 Linux 使用。

### 2.2 上传和首次启动

在 Windows 项目目录打开 PowerShell。将 `dev@lab.example.com` 换成实际账号和地址。非默认 SSH 端口给 `scp` 加 `-P 端口`，给 `ssh` 加 `-p 端口`。

```powershell
scp .\dist\adb-team-server.zip dev@lab.example.com:~/
ssh dev@lab.example.com
```

在 Linux 上使用准备运行服务的普通账号执行。已经有部署目录时，先备份旧代码，或换一个新目录试运行。

```bash
mkdir -p "$HOME/adb-team"
cd "$HOME/adb-team"
python3 -m zipfile -e "$HOME/adb-team-server.zip" .
python3 team_server.py --show-token
python3 team_server.py
```

- 第一次自动生成团队口令，默认保存在服务账号的 `~/.adb-team/token`。`--show-token` 只显示口令并退出。请通过内部安全渠道交付，避免把口令粘贴到聊天、截图、代码或日志。
- 前台运行期间保留这个终端，再另开一个 SSH 终端做检查。测试结束可按 Ctrl+C 停止，停止时所有当前转发会断开。
- 已经将 `team_server.py` 和 `ai_adb.py` 直接上传到同一个目录时，可以跳过解压。

在另一个 Linux 终端检查管理服务和端口。下面命令假定当前是运行服务的同一账号。

```bash
cd "$HOME/adb-team"
python3 -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health',timeout=3).read().decode())"
ADB_TUNNEL_TOKEN="$(cat "$HOME/.adb-team/token")" python3 ai_adb.py --list
```

健康检查应返回 `"service":"adb-team"` 和 `"protocol":2`。未连接任何同事时，期望总数 10、可用 10。如果可用不足，查看启动日志中列出的外部占用。

**管理员交给同事的信息**包括 SSH 地址、SSH 端口、管理端口、SSH 主机密钥的 SHA256 指纹、团队口令。每位同事使用获准的 SSH 账号或密钥。管理员可在服务器运行以下命令核对主机公钥指纹。

```bash
for pub in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$pub"; done
```

### 2.3 自定义端口

例如 8000、5040 被现有服务使用，改用管理端口 18080 和备用的第十个端口 5041。启动前结束自己刚刚测试的前台实例。

```bash
python3 team_server.py --port 18080 --ports 5030,5031,5032,5033,5034,5035,5036,5038,5039,5041
```

在 Windows 的“端口、密钥与 ADB 设置”同步修改**管理端口**。列表里的调试端口来自服务器，无需逐台配置。用 `ai_adb.py` 时加 `--server http://127.0.0.1:18080`。

| 设置 | 用途 |
|---|---|
| `--port` / `ADB_TUNNEL_PORT` | 管理端口，默认 8000 |
| `--ports` | 逗号分隔的调试端口，禁止重复、5037 或与管理端口相同 |
| `--token-file` | 指定口令文件路径，首次运行自动创建 |
| `ADB_TUNNEL_TOKEN` | 显式团队口令，优先于文件。建议使用默认生成的随机值 |
| `ADB_TUNNEL_ADB_VERSION` | 可选，给 `ai_adb.py` 校验服务器上的 adb 构建号，不会替用户更新 ADB |

### 2.4 验收通过后常驻运行（可选）

以下示例使用当前用户的 systemd 服务，路径对应第 2.2 节。先确认没有旧的同名用户服务，并结束前台实例。需要自定义参数时修改 `ExecStart`。不要同时启动两个实例。

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/adb-team.service <<'UNIT'
[Unit]
Description=ADB Team relay
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/adb-team
ExecStart=/usr/bin/python3 %h/adb-team/team_server.py
Restart=on-failure
RestartSec=3
UMask=0077

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now adb-team
systemctl --user status adb-team
journalctl --user -u adb-team -n 50 --no-pager
```

用户退出登录后仍需常驻时，联系管理员确认该账号是否允许开启 linger。没有用户级 systemd 时，可由运维使用现有进程管理器托管。回退时先通知正在调试的同事，再执行 `systemctl --user disable --now adb-team`。口令文件和代码会保留。

<a id="client"></a>
## 3. Windows 同事怎么用

1. 准备 `AdbForwardTeam.exe` 和 Windows 版 Android SDK Platform-Tools。EXE 内含 Python、界面和 SSH 组件，**没有捆绑 adb.exe**。可以把 platform-tools 加入 PATH，或在高级设置里填写 adb.exe 的完整路径。
2. 数据线连接手机，打开 USB 调试，在手机上允许本机调试。Windows 执行 `adb devices -l` 时应看到设备状态为 `device`。只对自己的设备操作。
3. 打开 EXE。填写服务器主机名或 IP，例 `lab.example.com`，不要加 `http://`。填 SSH 账号、SSH 密码或私钥、管理员发的团队口令和显示名。SSH 账号可以相同，显示名请用不同的姓名或工号。
4. 点“登录并查看端口”。首次连接先向管理员核对 SSH 主机指纹。密码和团队口令只在内存中使用。其他设置和信任的指纹保存在 `%USERPROFILE%\.adb-team\client.json`。
5. 根据下面的状态选择操作。成功后点“复制命令”，在服务器终端粘贴。调试期间保持程序运行。
6. 完成后点“断开转发”。仍可继续查看端口列表，换端口前先断开当前转发。“退出登录”或关闭窗口会同时结束转发。

| 看到的状态 | 可以怎么做 |
|---|---|
| 空闲 | 点该行“连接”，或点“自动分配空闲端口” |
| 使用中 | 查看姓名、机器和设备，优先用其他空闲端口。确实需要该端口时点“强制转发”并确认 |
| 我的转发 | 当前使用的端口。下方命令对应此端口 |
| 外部占用 | 该端口被其他进程占用，本程序不会强制结束它。释放后自动重新尝试监听 |

**强制转发会中断对方正在该端口上执行的命令**，包括安装、文件传输和日志。请先与同事沟通。确认时若占用记录已变，服务端拒绝接管。被接管方收到通知或在重连时被拒绝，不能自动抢回原端口。原使用者可以重新选择其他空闲端口。

**调试范围**　每个端口转发该电脑的整个本地 ADB 服务。多台手机都可见，设备栏显示在线序列号。未连接手机也能先建立转发，插入并授权后再刷新。端口用于区分电脑，不提供服务器账号间的权限隔离。能在服务器上访问本机监听端口的用户也能使用这些 ADB 连接。仅在可信团队服务器上运行，用完立即断开。

<a id="adb"></a>
## 4. 在服务器上执行 ADB 命令

示例假设“张三”使用 5030，“李四”使用 5031。**每次以客户端当前显示为准**。直接运行不带 `-P` 的 `adb devices` 通常会连接服务器自己的 5037。

```bash
adb -H 127.0.0.1 -P 5030 devices -l
adb -H 127.0.0.1 -P 5031 devices -l

# 同一电脑有多台设备时，把 SERIAL 换成目标序列号
adb -H 127.0.0.1 -P 5030 -s SERIAL shell getprop ro.product.model
adb -H 127.0.0.1 -P 5030 -s SERIAL shell getprop ro.build.version.release
adb -H 127.0.0.1 -P 5030 -s SERIAL logcat -d -t 50
```

经设备负责人授权后，可用 `adb -H 127.0.0.1 -P 5030 -s SERIAL install -r /path/app.apk` 安装服务器上的 APK。不要对转发口使用 `kill-server`，也不要执行 `adb connect 127.0.0.1:5030`，这里转发的是 ADB server 协议。

### 给服务器上的 AI 或脚本使用

`ai_adb.py` 可先检查在线占用记录、探测 ADB 协议，再调用 adb。多人版优先同时指定显示名和端口，执行设备命令再带 `-s SERIAL`。脚本会在执行前再次核对占用记录。共享服务器上不可只依赖端口号，接管后同一个号会指向另一台电脑。

```bash
cd "$HOME/adb-team"
# 服务账号可从自己的文件读取口令。其他账号使用管理员提供的私有环境配置。
export ADB_TUNNEL_TOKEN="$(cat "$HOME/.adb-team/token")"
python3 ai_adb.py --list
python3 ai_adb.py --user 张三 --port 5030 --probe-only
python3 ai_adb.py --user 张三 --port 5030 -- devices -l
python3 ai_adb.py --user 张三 --port 5030 -- -s SERIAL shell getprop ro.product.model
unset ADB_TUNNEL_TOKEN
```

`--` 后面是要传给 adb 的参数。没有明确目标时不要尝试别人的端口。多人版不按 SSH 来源 IP 匹配用户，所有管理连接都经过 SSH 回环转发。

<a id="accept"></a>
## 5. 上线前两人验收

先找两台获准调试的设备 A 和 B，只做读取操作。端口以实际分配为准。

- [ ] 两人同时登录，看到同一张 10 行表。没有外部冲突时，初始空闲 10 个。
- [ ] 甲选 5030、乙选 5031。双方在一次刷新内看到两条不同姓名和设备记录。分别执行 `devices -l`，序列号与两台电脑本地一致。
- [ ] 分别带 `-s` 查询手机型号。甲断开时，乙仍可查询 B。
- [ ] 甲重新连接 5030，乙先断开 5031。让甲在测试机运行 `logcat`。乙在甲同意后接管 5030，甲的日志流应结束，乙的 5030 应只列出乙电脑的设备。甲不能自动抢回。
- [ ] 乙短时断网并恢复，未被其他人占用时检查原端口恢复。若超过重试次数，重新登录。客户端异常退出且服务器没收到连接关闭时，约 25 秒后回收。
- [ ] 两人断开后表中空闲数恢复，服务器原有 5037 与其他业务正常。记录服务器系统、Python、两端 ADB 版本和验收结果，不记录密码和口令。

<a id="help"></a>
## 6. 排障

| 现象 | 处理 |
|---|---|
| SSH 登录失败 | 检查主机名、SSH 端口、用户名、密钥或密码。先在 Windows 终端用相同账号验证 SSH 能登录 |
| 提示主机指纹改变 | 暂停连接，联系管理员核实服务器是否重装或更换密钥。不要跳过核验 |
| SSH 登录成功但无法读取列表 | 在服务器检查 `/health`、管理端口、SSH 转发权限和所启动的脚本版本 |
| 团队口令错误 | 用运行服务的账号检查 `--show-token`。使用自定义口令文件或环境变量时要保持配置一致 |
| 启动提示端口被占用 | 区分管理端口与 ADB 数据端口。用第 2.3 节替换冲突项，保留其他程序 |
| 列表为空、unauthorized、offline | 本机核对 USB 调试授权、数据线、驱动及 `adb devices -l`。确认设备在线再在客户端刷新 |
| 被接管或提示占用变化 | 重新查看占用人，选择空闲端口，更新服务器命令。不要循环强制接管 |
| adb 版本不一致 | 对比两端 `adb version`，用团队统一版本。避免不同协议版本的客户端尝试重启对方的 adb 服务 |
| 找不到另一个用户的租约 | 检查显示名、端口、管理地址和是否已断开。不要删除用户过滤条件后随便挑一个设备 |

<a id="dev"></a>
## 7. 开发、测试和打包

```text
Linux 上的 adb -H 127.0.0.1 -P 5030
    → team_server.py 持有的 127.0.0.1:5030
    → 对应用户的 SSH 通道（管理与数据复用同一次 SSH 登录）
    → Windows AdbForwardTeam.exe
    → 本机 127.0.0.1:5037 → 已授权的 Android 设备
```

服务端持有固定端口，客户端只向服务器发起 SSH 连接。每条 ADB TCP 连接由单独的数据通道承载。端口占用记录保存在内存，服务重启后需要重新连接。控制通道每 5 秒心跳，约 25 秒无心跳关闭会话。重连只续原端口，不重复强制接管。服务端通过 `/status`、`/events` 提供带 `X-API-Token` 的本机查询，`/health` 不含租约信息。`/events` 仅保留最近 100 条内存事件。

| 文件 | 作用 |
|---|---|
| `team_server.py` | Linux 标准库服务端，负责监听、分配、会话和数据中继 |
| `team_client.py` | PyQt6 窗口、后台工作线程、登录和重连 |
| `team_link.py` | SSH、指纹核对、控制和数据通道、本机设备枚举 |
| `ai_adb.py` | 服务器侧命令助手，检查身份、端口与 ADB 协议 |
| `test_team.py` | 本机集成测试 |
| `requirements-team.txt`、`team.ico` | 新版 Windows 依赖和图标 |

在 Windows 项目目录执行。推荐 Python 3.10 以上。`py` 未注册时可换成已安装的 python.exe 完整路径。

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-team.txt
.\.venv\Scripts\python.exe test_team.py
# 已有可用本机 ADB 时，加入真实 adb devices 测试
$env:TEAM_TEST_ADB='1'
.\.venv\Scripts\python.exe test_team.py
Remove-Item Env:TEAM_TEST_ADB

.\.venv\Scripts\python.exe team_client.py
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onefile --windowed --name AdbForwardTeam --icon team.ico team_client.py
.\.venv\Scripts\python.exe -m zipfile -c dist\adb-team-server.zip team_server.py ai_adb.py README.md
```

本地测试使用临时 SSH 服务和回环端口，不能替代真实 Linux OpenSSH、不同网络及 USB 真机验收。部署时无需上传 `.venv`、`build` 或整个项目目录。

<a id="prompts"></a>
## 8. 可以直接交给其他 AI 的提示词

复制对应的一段，替换方括号中的内容。没有凭据时让 AI 使用已授权的 SSH 会话或环境配置。不要把密码、口令、私钥正文发给 AI。

### A. 交给有服务器权限的 AI 部署

```text
请在我已授权的 Linux 服务器 [主机名] 部署 ADB Team 多人版。部署包位于 [路径]，服务账号为 [账号]。
先读包内 README.md，确认目标是 team_server.py 和 ai_adb.py。检查 Python、adb version、SSH 本机转发权限及管理端口 8000 和 10 个调试端口的冲突。保留 5037 和既有业务，不要杀进程或对公网开放这些端口。有冲突时在可用端口中替换并记录实际参数。
先用普通用户启动，确认 /health 返回 protocol 2，通过 ai_adb.py --list 核对总数和可用数。不要在回复中输出团队口令、密码或私钥。提供管理员本人查看口令的方法。
如已授权长期托管，再配置用户级 systemd，验证启动、日志和回退方式。最后给出 Windows 端要填的主机、SSH 端口、管理端口、指纹核验方式，以及尚未完成的真机验收项。没有权限执行的步骤要明示，不要把本机模拟测试写成生产验收。
```

### B. 交给服务器上的 AI 调试指定设备

```text
我通过 ADB Team 连接了一台设备。我的显示名是 [姓名]，端口是 [端口]，设备序列号是 [SERIAL]，脚本目录是 [目录]。本次任务为 [具体调试目标]。
请在服务器本机使用已有的 ADB_TUNNEL_TOKEN 环境配置，不打印口令。先用 python3 ai_adb.py --user [姓名] --port [端口] --probe-only，再带同样的用户和端口执行 -- devices -l。确认序列号一致且状态为 device 后再执行任务，设备命令统一带 -- -s [SERIAL]。
如果占用人、端口或设备不匹配，立即停止并报告。不要自动选用其他人的设备、抢占端口、执行 kill-server 或修改其他连接。默认只读，安装、卸载、清数据或重启等操作须有明确授权。最后汇报实际命令、关键输出和未验证项。
```

### C. 交给开发 AI 继续维护

```text
请在 当前仓库中 继续维护 ADB Team 多人版，先阅读 README.md、team_client.py、team_link.py、team_server.py、ai_adb.py 和 test_team.py。
目标是 [具体需求或错误现象]。先复现，再修改代码并补充回归测试。保留服务器只监听 127.0.0.1、默认 10 个端口跳过 5037、所有权切换时断开旧流、过期确认不能踢新用户、掉线后不能抢回已被接管端口的约束。
运行 test_team.py 和可用的真实 adb devices 测试。验证 Windows 界面，包括出错、取消、关闭和重连。重新打包 dist\AdbForwardTeam.exe 和 dist\adb-team-server.zip，同步 README，说明哪些是模拟通过、哪些有真实环境证据、还需要谁做什么。不要读取或输出真实密码口令，也不要改动正在使用的同事连接。
```

### D. 交给验收 AI 排障

```text
请按 README 第 5 节协助两位同事验收 ADB Team。已知现象为 [现象]，操作系统和版本为 [版本]，脱敏日志如下 [日志]。
先区分 SSH 登录、管理端口与口令、端口是否在线、本机 adb 与 USB 授权、服务器命令是否选错端口这几个环节。优先做只读检查，每步记录预期和实际结果。不要停止已有服务或接管生产端口。强制接管只在两人同意的测试端口操作。最后输出通过项、失败原因、修复步骤和复验命令。
```

