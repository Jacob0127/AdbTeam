# ADB Team

<p align="center">
  <strong>把连接到 Windows 电脑上的 Android 设备，安全转发到 Linux 服务器进行 ADB 调试。</strong>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#功能特性">功能特性</a> ·
  <a href="#服务器部署">服务器部署</a> ·
  <a href="#windows-客户端">Windows 客户端</a> ·
  <a href="#故障排查">故障排查</a>
</p>

ADB Team 是一个面向小团队的 Android 调试工具。每台 Windows 电脑连接自己的设备，通过 SSH 把本机 ADB 服务转发到 Linux 服务器。服务器为每位成员分配独立端口，团队成员即可在服务器上分别操作自己的设备。

默认最多支持 **10 个并发端口**，启动时仅监听 3 个，按使用率动态扩容，并自动跳过系统 ADB 常用的 `5037`。无需向公网暴露管理端口，也无需把手机直接连接到服务器。

> [!NOTE]
> 已验证单台 Windows 电脑连接真机后，可以通过服务器端口执行 ADB 命令。多台 Windows 电脑连接不同设备的并发场景仍需完成最终验收。

## 功能特性

- **多人同时使用**：每位成员占用一个独立端口，默认最多 10 人。
- **设备信息可见**：显示端口、使用人、计算机名、设备序列号和 ADB 版本。
- **灵活分配端口**：支持自动分配和手动选择空闲端口。
- **安全接管**：确认后接管端口，旧连接会收到通知并失效。
- **断线恢复**：短暂断网后可以尝试恢复原端口。
- **心跳回收**：客户端异常退出后，服务端自动回收租约。
- **本机回环监听**：管理与 ADB 端口仅监听 `127.0.0.1`。
- **SSH 指纹校验**：首次连接确认服务器身份，指纹变化会阻止登录。
- **命令助手**：按显示名或端口选择目标，并在执行前再次核对租约。

批量启停服务由独立的管理员工具 `AdbForwardAdmin.exe` 提供，普通成员使用的 `AdbForwardTeam.exe` 不包含管理功能。

## 工作原理

```text
Android 设备
     │ USB 调试
     ▼
Windows 电脑 · adb server :5037
     │
     ▼
AdbForwardTeam.exe
     │ SSH
     ▼
Linux 服务器 · team_server.py
     │
     ├── 127.0.0.1:5030  → 服务器上的 adb 命令
     ├── 127.0.0.1:5031  → 另一位成员
     └── ...

管理接口：127.0.0.1:8000
```

服务端持有动态 ADB 端口池，Windows 客户端主动建立 SSH 连接。服务器收到 ADB 连接后，会把每条流通过对应客户端的 SSH 通道转发到 Windows 本机 ADB 服务。

端口占用记录保存在内存中，服务端重启后需要客户端重新连接。

## 快速开始

### 环境要求

| 位置 | 需要准备 |
|---|---|
| Linux 服务器 | SSH、Python 3.10+、Linux 版 Platform-Tools |
| Windows 电脑 | Android 设备、USB 驱动、Platform-Tools、客户端 EXE |
| 网络 | Windows 能 SSH 登录服务器，并允许端口转发 |

Windows 上先确认设备状态：

```text
adb devices -l
```

状态应为 `device`：

```powershell
P03D205093812428       device product:... model:...
```

如果显示 `unauthorized`、`offline` 或列表为空，请先处理手机授权、USB 调试和驱动问题。

### 三步启动

1. 管理员在 Linux 服务器上传服务端，并用 `AdbForwardAdmin.exe` 批量开启服务。
2. 每位成员在 Windows 打开 `AdbForwardTeam.exe`，为要使用的服务器填写连接信息。
3. 登录并选择端口，然后在服务器执行客户端显示的 ADB 命令。

> 只有管理员需要 `AdbForwardAdmin.exe`。普通成员只拿到 `AdbForwardTeam.exe`，看不到任何服务管理入口。

## 服务器部署

### 1. 上传服务端

在 Windows 项目目录打开 PowerShell：

```text
cd D:\ideaCode\adbtool
$Server = "dev@lab.example.com"

scp .\dist\adb-team-server.zip "$Server:/tmp/"
ssh $Server
```

如果 SSH 使用非默认端口，为 `scp` 添加 `-P 端口`，为 `ssh` 添加 `-p 端口`。

### 2. 解压并启动

在服务器执行：

```powershell
mkdir -p "$HOME/adb-team"
cd "$HOME/adb-team"
python3 -m zipfile -e /tmp/adb-team-server.zip .

python3 team_server.py
```

服务不再需要团队口令。请保持 `team_server.py` 终端运行。服务默认监听：

| 类型 | 地址 |
|---|---|
| 管理端口 | `127.0.0.1:8000` |
| ADB 端口 | 初始 `127.0.0.1:5030-5032`，动态扩容至最多 10 个 |

### 3. 准备 Linux ADB

如果服务器没有 `adb`，可以下载 Linux 版 Platform-Tools：

```text
curl -fL \
  -o /tmp/platform-tools-latest-linux.zip \
  https://dl.google.com/android/repository/platform-tools-latest-linux.zip

python3 -m zipfile -e \
  /tmp/platform-tools-latest-linux.zip \
  "$HOME/adb-team"

chmod +x "$HOME/adb-team/platform-tools/adb"
export PATH="$HOME/adb-team/platform-tools:$PATH"

adb version
```

每个新开的服务器终端都需要恢复 `PATH`：

```bash
export PATH="$HOME/adb-team/platform-tools:$PATH"
```

### 4. 检查服务

```bash
python3 -c "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8000/health', timeout=3).read().decode())"

ss -ltn | grep -E ':(8000|5030|5031|5032|5033|5034|5035|5036|5038|5039|5040)([[:space:]]|$)'
```

健康接口应包含：

```bash
{"ok":true,"service":"adb-team","protocol":2}
```

### SSH 转发要求

服务端通过 SSH `direct-tcpip` 通道工作。若服务器有限制，管理员需要检查：

- `AllowTcpForwarding local` 或 `yes`
- `PermitOpen` 是否允许管理端口和 ADB 端口
- 账号、密钥或堡垒机是否限制端口转发

管理端口和 ADB 端口都不需要对外开放，也不需要启用 `GatewayPorts`。

## Windows 客户端

运行：

```json```
dist\AdbForwardTeam.exe
```

填写客户端左侧的信息：

| 字段 | 示例 | 说明 |
|---|---|---|
| SSH 服务器 | `lab.example.com` | 主机名或 IP，不要加协议前缀 |
| SSH 账号 | `dev` | 服务器登录账号 |
| SSH 密码 | `********` | 使用密钥时可留空 |
| 我的显示名 | `张三` | 多人使用时保持唯一 |

打开“端口、密钥与 ADB 设置”，按需配置：

| 设置 | 默认值 | 说明 |
|---|---|---|
| SSH 端口 | `22` | 非默认 SSH 端口时修改 |
| 管理端口 | `8000` | 必须与服务端一致 |
| 服务目录 | 留空自动发现 | 可选，仅在自动发现失败或有多个安装时填写 |
| SSH 私钥路径 | 空 | 使用密码登录时留空 |
| ADB 路径 | `adb` | 可填写 Windows `adb.exe` 完整路径 |

首次登录会显示 SSH 主机指纹，请先向管理员核对。确认后点击“登录并查看端口”。

### 管理员工具：批量管理服务（仅管理员）

`AdbForwardAdmin.exe` 是独立程序，只分发给管理员，普通客户端不包含这些能力。它维护自己的服务器清单 `~/.adb-team/admin.json`，与普通成员客户端的 `client.json` 完全隔离。首次使用时可点“从客户端配置导入服务器”，把本机已有服务器一键导入管理端。

管理员登录时可勾选“记住用户名和密码”和“以后启动时自动登录”。密码由 Windows
DPAPI 加密后保存在当前 Windows 用户目录，不能直接在其他电脑上读取。关闭管理端窗口时，
可选择最小化到系统托盘或退出，并可勾选“记住本次选择”；之后可从托盘菜单重新打开或退出。

管理端最多同时使用 8 条 SSH 连接完成检查和启停。每台服务器显示：

- 服务是否运行，以及 `team_server.py` 的 PID；
- 管理接口是否正常；
- 当前端口总数、空闲端口和使用中端口；
- 失败原因和最近日志，双击服务器可查看。
- 日志保留原始换行并支持滚动；“使用中”人数可点击，查看端口、状态、使用人、计算机、设备序列号和操作详情。

服务已处于“运行中”时，该行的“开启”按钮会置灰，避免重复启动；日志提示只出现在服务器条目上，表格空白区域不会显示操作提示。

“全部开启”和“全部关闭”会先确认再执行，单台失败不影响其他服务器。关闭会终止该服务器上的现有转发，因此正在使用的服务器会短暂中断，客户端随后会尝试恢复原端口。

管理员端会自动发现服务器上的 `team_service.py`：优先使用配置目录，其次读取正在运行的 `team_server.py` 路径，最后在常见目录有限深度搜索。每台服务器可在编辑时填写“服务目录”作为可选覆盖项。目录内必须包含 `team_service.py`，并且登录账号可读写该目录。管理端有独立的 SSH 主机指纹机制：首次连接某台服务器时状态会显示“待确认指纹”，核对指纹后点“确认指纹”即可，不会把管理端口开放到公网。

批量开启会复用 `server.json` 中上次的启动参数；如果服务原先由命令行直接启动，关闭时会从进程命令行保存参数供下一次开启使用。管理端只需要服务器的 SSH 凭据，不再需要团队口令。

把 `adb-team-server.zip` 放在本机的 `AdbForwardAdmin.exe` 同目录后，可点击“更新服务端”一次更新所有已配置服务器。管理端始终留在本机运行，不会上传到服务器；程序只接受恰好包含 `team_server.py`、`team_service.py`、`ai_adb.py`、`README.md` 四个文件的服务端压缩包，并通过 SSH 上传、备份旧文件并替换。原本运行中的服务会自动重启，原本停止的服务保持停止。新服务启动失败时会自动恢复旧文件并重新启动旧服务。

### 选择端口

点击空闲端口的“连接”，或点击“自动分配空闲端口”。

连接成功后，客户端会生成服务器命令，例如：

```text
adb -H 127.0.0.1 -P 5030 devices -l
```

在服务器终端执行该命令。看到 Windows 电脑上的设备序列号，说明转发链路已经建立。

### 托盘、设置与断开重连

客户端以可滚动服务器列表管理多个连接。每个服务器占一行，可在行内点“设置”编辑，点“−”单独删除，勾选多行后点顶部“−”批量删除；右上角“+”新增连接。已登录时选择另一行会自动断开当前服务器并连接目标服务器。SSH 密码由每个服务器单独选择是否保存，切换服务器不会影响其他服务器。

客户端留在系统托盘时，可右键选择“切换服务器（自动分配空闲端口）”，直接切换到目标服务器；登录成功后会自动占用一个空闲端口建立转发，不需要回到主窗口。

设置中可以开启：

- 开机自动启动
- 启动时自动连接
- 设备插拔通知
- 无在线设备时停止转发
- 无设备检查间隔（默认 60 秒）

- 关闭主窗口后程序会留在系统托盘，转发不会停止。
- 右键托盘图标可以选择“设置”或“退出 ADB Team”。
- 右键托盘图标或打开设置，可点“打开日志目录”查看运行日志。
- 点击“断开转发”会释放当前端口。
- 退出登录会结束当前转发；托盘菜单“退出 ADB Team”才会结束整个客户端。
- 短暂断网后，如果原端口没有被其他人接管，可以尝试重连。
- 被其他人接管后，旧客户端不能自动抢回原端口。

客户端的运行日志位于 `~/.adb-team/logs/client.log`，按 2 MB 自动轮转并保留 5 份历史日志。原生崩溃信息写入同目录的 `client-crash.log`；日志会记录连接切换、重试、设备检查失败和每分钟健康状态，不记录密码。

## 在服务器上执行 ADB 命令

### 查看设备

```bash
adb -H 127.0.0.1 -P 5030 devices -l
```

### 执行设备命令

```bash
adb -H 127.0.0.1 -P 5030 -s SERIAL \
  shell getprop ro.product.model

adb -H 127.0.0.1 -P 5030 -s SERIAL \
  shell getprop ro.build.version.release

adb -H 127.0.0.1 -P 5030 -s SERIAL \
  logcat -d -t 50
```

参数说明：

- `5030` 必须替换为客户端当前显示的端口。
- `SERIAL` 必须替换为目标设备序列号。
- 同一电脑有多台设备时，执行设备命令必须带 `-s SERIAL`。
- 不要对转发端口执行 `adb connect 127.0.0.1:5030`。
- 不要对转发端口执行 `kill-server`。

每个端口代表一台 Windows 电脑的整个本地 ADB 服务，因此该电脑上授权的设备都会出现在列表中。

## 多人使用

每位成员使用唯一的显示名，并选择不同端口：

| 成员 | 显示名 | 端口 | 目标设备 |
|---|---|---|---|
| 张三 | `张三` | `5030` | 张三电脑上的设备 |
| 李四 | `李四` | `5031` | 李四电脑上的设备 |

服务器上分别执行：

```bash
adb -H 127.0.0.1 -P 5030 devices -l
adb -H 127.0.0.1 -P 5031 devices -l
```

当端口被其他人接管时，同一个端口会指向另一台 Windows 电脑。执行安装、卸载、重启等有副作用的命令前，应再次核对设备序列号。

### 强制接管

强制接管会中断原用户正在该端口上运行的命令，包括：

- 安装或卸载
- 文件传输
- `logcat`
- 长时间运行的 `adb shell`

只在双方明确沟通后使用。被接管后的旧客户端不能自动抢回原端口。

## 服务启停

服务端不会按空闲时间自动退出，只由管理员通过管理端或
`python3 team_service.py stop` 主动停止。

## 动态端口池

默认启动时只监听 3 个端口。使用率达到 70% 时扩容当前容量的 50%，最多使用 `--ports` 中配置的全部候选端口。

```bash
python3 team_server.py \
  --ports 5030,5031,5032,5033,5034,5035,5036,5038,5039,5040 \
  --initial-capacity 3 \
  --scale-threshold 70 \
  --scale-step 50 \
  --scale-down-after 300
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--ports` | `5030–5036,5038–5040` | 全部候选端口，也是扩容上限 |
| `--initial-capacity` | `3` | 启动时监听的端口数量 |
| `--scale-threshold` | `70` | 使用率达到多少百分比时扩容 |
| `--scale-step` | `50` | 每次扩容当前容量的百分比 |
| `--scale-down-after` | `300` | 使用率低于 30% 持续多少秒后缩容，设为 `0` 可关闭自动缩容 |

扩容只会启用候选列表中的后续端口；缩容只会关闭空闲的尾部端口，正在使用的端口不会被关闭。状态接口会返回 `capacity`、`maximum` 和 `usage_percent`。

## 自定义端口

## 命令助手

`ai_adb.py` 适合服务器上的脚本或 AI 使用。它会在执行前查询租约，并确认目标显示名、端口和 ADB 通道。

```bash
python3 ai_adb.py --list
python3 ai_adb.py --user 张三 --port 5030 --probe-only
python3 ai_adb.py --user 张三 --port 5030 -- devices -l
python3 ai_adb.py --user 张三 --port 5030 \
  -- -s SERIAL shell getprop ro.product.model
```

如果 ADB 参数包含与脚本同名的开关，用 `--` 分隔：

```text
python3 ai_adb.py --user 张三 -- \
  -s SERIAL shell dumpsys battery
```

多人共用服务器时，建议同时指定 `--user` 和 `--port`。

## 长期运行

服务端提供独立的后台管理脚本：

```bash
python3 team_service.py start
python3 team_service.py status
python3 team_service.py stop
python3 team_service.py restart
```

日志写入同目录的 <code>server.log</code>，PID 写入 <code>server.pid</code>。停止脚本会核对进程命令行，避免误停其他程序。

自定义参数：

```bash
python3 team_service.py start --port 8000 --ports 5030,5031,5032
```

如果希望登录后也常驻，可使用 systemd 用户服务。不要同时运行后台脚本和 systemd 实例。

```bash
systemctl --user enable --now adb-team
systemctl --user status adb-team
journalctl --user -u adb-team -n 100 --no-pager
```

## 输入校验

客户端和服务端会在保存或启动前检查输入边界：

- 服务器地址不能为空，最长 253 个字符，只允许主机名、IPv4 或带方括号的 IPv6 字符。
- 配置名称最长 64 个字符，不能包含控制字符。
- 用户名不能包含空格、斜杠、`@` 或冒号，最长 64 个字符。
- SSH 密码不能包含空格或控制字符，最长 256 个字符。
- SSH 端口和管理端口必须是 1–65535 的整数，不能使用 5037。
- 密码与 SSH 私钥至少填写一个。
- 无设备检查间隔必须在 5–86400 秒之间。
- 服务端端口列表必须为逗号分隔的整数，不能重复，也不能包含 5037。
- 扩容阈值和步长必须在 1–100 之间，等待时间不能为负数。

## 安全说明

ADB Team 面向受信任团队的内部网络，不提供服务器账号之间的细粒度权限隔离。

- 管理端口和 ADB 端口只监听服务器 `127.0.0.1`。
- 不要在公网开放 `8000` 或 `5030-5040`。
- 不需要开启 SSH `GatewayPorts`。
- 首次连接必须核对 SSH 主机指纹。
- 不要提交个人配置、SSH 密钥或日志。
- 强制接管前先通知正在使用端口的人。
- 仅对自己负责的设备执行安装、卸载、清数据或重启操作。

## 当前验证状态

已经验证：

- Linux/OpenSSH 环境下的服务端启动。
- `/health`、`/status` 和错误口令 `401` 响应。
- Windows 经真实 SSH 隧道访问服务端。
- 10 个并发控制租约和标准库数据流。
- 随机二进制数据逐字节往返。
- 强制接管、旧凭据拒绝和释放端口。
- 空闲端口的 ADB 拒绝响应。
- 单台 Windows 电脑连接真机后，通过服务器端口执行 ADB 命令。

仍需验收：

- [ ] 两台或多台 Windows 电脑分别连接设备，并从不同端口执行 `adb devices`。
- [ ] 多位成员分别执行 `adb shell`，确认端口与设备对应。
- [ ] 在双方同意后测试强制接管。
- [ ] 测试断网恢复、异常退出和心跳超时。
- [ ] 记录服务器系统、Python、ADB 版本和最终验收结果。

## 故障排查

| 现象 | 排查方式 |
|---|---|
| SSH 登录失败 | 在 Windows 终端用相同账号测试 `ssh`，检查端口、密码或密钥 |
| 主机指纹变化 | 暂停连接，联系管理员核实服务器密钥是否更换 |
| 登录成功但没有端口列表 | 检查 `/health`、管理端口和 SSH `direct-tcpip` 权限 |
| 启动时端口被占用 | 更换端口，不要停止其他业务进程 |
| `adb devices` 列表为空 | 在 Windows 本机检查 USB 调试、驱动和 `adb devices -l` |
| 设备状态为 `unauthorized` | 在手机上重新允许本机调试 |
| 设备状态为 `offline` | 重新连接 USB、切换 USB 模式或重启 USB 调试 |
| 被接管或占用变化 | 刷新列表并选择空闲端口 |
| ADB 版本不一致 | 对比两端 `adb version`，统一 Platform-Tools 版本 |
| SSH 登录后命令卡住 | 检查服务器 ADB 版本、Windows 客户端是否在线、端口是否被接管 |

## 常见检查命令

```powershell
# 健康状态
curl -s http://127.0.0.1:8000/health

# 端口池
curl -s http://127.0.0.1:8000/status

# 最近事件
curl -s http://127.0.0.1:8000/events

# 当前监听端口
ss -ltn | grep -E ':(8000|5030|5031|5032|5033|5034|5035|5036|5038|5039|5040)'
```

## 开发与构建

### 项目结构

```powershell
team_server.py         Linux 服务端
team_service.py        Linux 服务后台管理脚本
team_config.py         Windows 客户端配置与凭据管理
team_client.py         PyQt6 Windows 客户端
team_link.py           SSH、租约和数据通道通信层
ai_adb.py              服务器端 ADB 命令助手
test_team.py           集成测试
requirements-team.txt  Windows 依赖
```

### 安装 Windows 依赖

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-team.txt
```

### 运行客户端

```powershell
.\.venv\Scripts\python.exe team_client.py
```

### 运行测试

```powershell
.\.venv\Scripts\python.exe test_team.py
```

已有本机 ADB 时：

```powershell
$env:TEAM_TEST_ADB = "1"
.\.venv\Scripts\python.exe test_team.py
Remove-Item Env:TEAM_TEST_ADB
```

集成测试使用临时回环端口和内存 SSH 服务，不能替代真实 Linux OpenSSH、跨网络和 USB 真机验收。

### 构建 Windows 客户端

```text
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --onefile --windowed --name AdbForwardTeam --icon team.ico team_client.py
```

生成服务端压缩包：

```text
.\.venv\Scripts\python.exe -m zipfile -c dist\adb-team-server.zip team_server.py team_service.py ai_adb.py README.md
```

### 发布

发布通过 GitHub Actions 自动完成。更新客户端前，先修改 `version.py` 中的
`APP_VERSION`，然后提交并推送与版本完全一致的标签：

```text
git tag v1.1.17
git push origin v1.1.17
```

标签触发工作流后会自动运行测试、构建 `AdbForwardTeam.exe` 和
`AdbForwardAdmin.exe`、生成服务端压缩包，并发布：

- `AdbForwardTeam.exe`
- `AdbForwardAdmin.exe`
- `adb-team-server.zip`
- `update.json`（版本、更新说明和 SHA-256 校验值）

两个 Windows 程序会在启动后自动检查最新的 GitHub Release。发现版本高于本机后，
会提示更新内容；用户确认后程序下载新版本、验证 SHA-256，再通过隐藏的 PowerShell
替换脚本退出当前进程并重新启动。若当前 EXE 所在的安装目录需要管理员权限才能写入，
Windows 会显示一次 UAC 确认；普通成员接受后即可完成更新。普通成员只需保留第一次分发的 EXE，之后直接在
应用侧边栏或菜单点击“检查更新”。管理员端也可在顶部点击“检查更新”。

若需要手工创建发布清单，可在两个 EXE 已生成后运行：

```text
python release_manifest.py --repository Jacob0127/AdbTeam --tag v1.1.17 --version 1.1.17 --dist dist --notes "更新说明"
```

不要发布个人配置、SSH 密钥或日志。

## 贡献

提交修改前请：

1. 复现问题并说明影响范围。
2. 保留服务端仅监听 `127.0.0.1` 的约束。
3. 保留端口所有权、心跳和接管行为。
4. 运行现有测试和可用的真机测试。
5. 同步更新 README 和发布说明。

## 许可证

当前仓库尚未声明许可证。公开发布或允许外部使用前，请由维护者补充合适的 `LICENSE` 文件。
