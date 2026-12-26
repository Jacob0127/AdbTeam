# v1.1.38 轻量化优化与同机 A/B 证据

本文记录集成后“功能已包含、优化尚未实施”的基线 `e8e518e` 与优化后同一工作树的可复现结果。原始 JSON、脚本和构建归档保存在已被 `.gitignore` 忽略的 `.workbuddy/v1138/`；该目录不进入 Git、安装包或发布清单。审计工作树及其证据保持只读。

## 复核环境与边界

- Windows 10 10.0.19045、i7-6700K（4 物理核/8 逻辑线程），任务专用 CPython 3.14.6、PyQt6 6.10.2、Paramiko 5.1.0、PyInstaller 6.22.3、psutil 7.2.2。正式 EXE 是 onefile 构建，不是 CPython 3.12 的 GitHub Actions 编译结果；两者用同一依赖清单与 spec，但二进制大小/摘要必须分别记录。
- 每轮使用新的隔离 `USERPROFILE/HOME/TEMP/TMP/APPDATA/LOCALAPPDATA`，故意设置不存在的 ADB 路径和伪 SSH/Link。没有操作真实 ADB 设备、外部服务器或真实更新部署。
- `offscreen` 只测 Qt 逻辑与锁轮询，不含真实桌面合成和 IME 注入；`windows` 原生样本含本机 IME/Win32 线程/句柄，轮次波动更大。Windows WorkingSet/Private 不等于 Linux RSS；线程/句柄/TCP 不等于 Linux task/fd。一行 CPU 计时脉冲约 15.625 ms，未超过脉冲的差异不能当成精确百分比。
- 服务端在本机回环运行同源 `team_server.py`，管理端口与 5 个候选端口随机分配，初始 3 个有效端口、无 5037。四流活动使用真实 `Link.attach/forward/tick/release`、真实 `/v2/stream` 与本地回显替身；每 250 ms 每流 65,537 B，共 436 轮；每方向 28,573,696 B。

## 1. 无 control 的客户端 Worker：保留

集成功能已把原 30 ms 轮询改成 250 ms；其伪 Link 没有 control 通道时仍会每轮调用一次空 `tick`。v1.1.38 在 `control is None` 时不再 tick，改为阻塞等待下一次 3 秒 `/status`；`Queue.put` 命令立即唤醒，`stop.set()` 写入取消令牌，因此取消不必等 3 秒。真实 `control` 就绪时保持 250 ms 非阻塞 `recv_ready`、5 秒 ping/18 秒失联判断及独立阻塞数据转发线程，不新增线程或 socket。

| 12 秒真实 `Worker.cycle`（无 Qt/SSH） | 基线 | 优化后 |
|---|---:|---:|
| `tick` 次数/秒，中位（3 轮） | 46 次 / 3.83 | 0 / 0 |
| 自愿上下文切换，中位 | 143 | 24（−83.2%） |
| 每轮 `/status` 调用 | 3 | 3（每 3 秒不变） |
| CPU 计时脉冲 | 3 个样本均 1 脉冲 | 2 个 0、1 个 1 脉冲 |
| 退出/join | 正常 | 正常；命令与取消另有实时 <0.4 s 测试 |

完整 Qt 客户端 31 秒伪转发活动也记录到 `fake_transport_tick` 116→0，Worker 正常 join/release，无残留 Python 活动线程。整进程自愿切换中位 3,822→6,277 并未下降，且启动/画面/IME 噪声远大于 Worker 的几十次切换；因此不把整进程 CPU/切换包装成 P1 的确定收益。同环境配对的整进程 CPU 中位 5.09→5.19 s（+1.8%，范围重叠），停机态 WS 峰值约 +0.2%，均未越过 5% 回退线；可验证的实际收益是没有 control 时不发空 tick、Worker 唤醒下降约八成。

活跃 control 路径仍每 250 ms tick。事件化 control 读取若要同时等待 Paramiko channel 与命令队列，需增加唤醒线程/替换整个队列协议，复杂度和回归范围明显高，本轮不做。

## 2. 服务端端口池与管理监听：保留

基线端口池 `serve()` 固定 250 ms `select/wait` 后无条件 `sweep()`；管理端 `HTTPServer.serve_forever()` 默认再每 500 ms 返回。现在端口池按 waiting 的 12 秒 open deadline、owner 的 25 秒心跳、300 秒缩容、阻塞端口 3 秒重试中最近的单调截止时间计算一次等待；监听 socket 仍即时唤醒接受新 ADB 连接。两对仅绑定 `127.0.0.1` 的 UDP socket 传递扩容、接管、pair/drop、关闭与迁移事件；管理监听同样用事件唤醒优雅停机。没有新增线程、固定 tick 或忙等。

| 端口池空闲 12 秒 | 基线 | 优化后 |
|---|---:|---:|
| `sweep` 次数，3 轮 | 46 / 46 / 46 | 1 / 1 / 1，全部只来自显式关闭唤醒 |
| 稳定运行中的定期 sweep | 约 3.83 次/秒 | 0 |
| 停止/清理 | 正常 | 唤醒后立即 join、socket 全关闭 |

自动测试以注入单调时钟验证：open 在 111.999 保留、112.0 清理；owner 在 124.9 保留、125.1 清理；低使用 299.9 不缩容、300.1 缩容；扩容直接唤醒睡眠的 serve 线程。与既有并发接管/回显、真实重启恢复和新增验收一起覆盖并发、超时和清理。

Windows Python 代理 66 秒空闲中位值：CPU 均低于一个计时脉冲（稳态 0 脉冲；启动累计约一个脉冲），WS 27.17→27.31 MiB（+0.5%）、Private 18.53→18.65 MiB（+0.6%），线程 7→7，句柄 137→141，稳定 TCP 端点 4→4；一个样本启动瞬态曾数到 5。增加 4 个常驻句柄是两对回环 UDP 唤醒 socket 的固定成本，不随周期增长。最初使用 `socket.socketpair()` 的 Windows 实现暴露 4 个 TCP 端点及较多句柄，已改为 UDP 后回退到上述更小边界。

四流活动每轮字节、436 轮、28 次周期 `/status`、心跳和 0 条释放诊断报告均与基线完全一致。优化后 CPU 中位 2.75 s（范围 1.50–4.13），同环境配对重跑的基线中位 3.98 s（范围 3.91–6.02）；范围重叠，故只记录观测到的中位下降约 31%，不把全部差值归因于本次改码。活动 WS 28.08→28.18 MiB、Private 20.39→20.50 MiB、线程 14→14、句柄 178→182，与固定唤醒 socket 成本相符；管线吞吐和半关闭/释放语义未改变。

## 3. 管理端已验证摘要缓存：保留

`RemoteServerStatusCache` 每 5 分钟过期后仍向两个源取轻量元数据，但 `VerifiedPackageCache` 对已完成完整下载、大小、SHA-256、ZIP 结构、真实包内 `RELEASE` 验证的公开源记录不可变摘要 `(source, version, size, sha256)`。命中只复用这份最小记录，不缓存 zip、可执行内容、URL 或令牌；最多 32 条，线程锁 + LRU 淘汰。源、版本、大小或任一摘要变化立即 miss 并重新验证；元数据失败不会因为旧缓存仍存在就显示“最新”；显式强制刷新绕过并重新下载验证，若在途又收到 force 会合并为下一轮强制验证。

| 同摘要三轮状态检查（内存公开源替身） | 基线 | 优化后 |
|---|---:|---:|
| 整包下载 | 6 | 2（仅首轮） |
| 后续两轮整包下载 | 4 | 0 |
| 下载字节 | 2,826 B 替身 | 942 B 替身 |
| 元数据请求 | 6 | 6（每轮仍刷新） |
| 三轮均 force | 6 | 6，仍逐字节完整验证 |

自动化还覆盖同版不同摘要只重验对应源、新版本 miss、同摘要不同源不串用、GitHub 令牌轮换不进入缓存且新令牌仍发往 API、双源失败重回未知、缓存有界/不可变，以及管理器 force 传递。真实发布周期收益约为每个源各保存/下载一次 `adb-team-server.zip`（v1.1.38 本构建 29,178 B，两个源约 57 KiB/五分钟；以各托管源实际字节为准），同时仍保留每轮元数据网络成本。

## 4. QtPdf 独立构建裁剪：保留

PyInstaller 的 PyQt6 hook 会带入 `Qt6Pdf.dll` 与 `imageformats/qpdf.dll`，仅设 `Analysis.excludes` 不足以去掉二进制。两个独立 spec 保留该 Python excludes 作为防线，并过滤这两个非必需二进制；没有排除 `opengl32sw.dll`、Core/Gui/Widgets、平台插件或 imageformats 的其他格式。

同源码、同 venv、同 PyInstaller 的未过滤与最终构建对照：

| 制品 | 未过滤 EXE | 最终 EXE | 大小减少 |
|---|---:|---:|---:|
| AdbForwardTeam.exe | 43,521,589 B | 40,655,584 B | 2,866,005 B |
| AdbForwardAdmin.exe | 43,483,657 B | 40,616,685 B | 2,866,972 B |

两份归档都将两个 PDF 条目从 193 个变为 191 个：删除 `Qt6Pdf.dll`（包内 2,844,928 B / 解压 5,519,672 B）及 `qpdf.dll`（21,702 / 42,296 B），总解压减少 5,561,968 B。归档读取器确认 PYZ 无 `PyQt6.QtPdf*`，同时仍含 `opengl32sw.dll`、`Qt6Core/Gui/Widgets.dll` 与所需平台/图标依赖。两个 EXE 的原生与 offscreen 全生命周期启动、`--self-test`、更新协调器与托盘构造均退出 0；独立自动测试在清理的 `_MEIPASS/PYTHONHOME/PYTHONPATH` 环境中复查两包无 PDF、结构完整且自检退出 0。原生启动累计 CPU 与峰值内存均下降，offscreen 单轮也下降；不据此给出生产环境精确节约承诺。

## 暂缓与未采用

- GUI 每 3 秒全量重建表/指标：31 秒伪活动没有持续内存增长，改持久模型/角色/焦点/delegate 的界面回归风险高，可能收益仅在大池长时运行成立。本轮保留，避免无证据大重构。
- `opengl32sw.dll`：这是无 GPU/RDP/旧驱动的软件 OpenGL 后备，不能因体积大删除。
- Paramiko/cryptography、OpenSSL、SHA-256/ZIP 校验、SSH 主机指纹/认证、ADB 设备/lease 二次核验、`copy_bytes` 半关闭与每流阻塞线程是安全或实时转发本体，未降级。
- QtNetwork/QSvg/其他 Qt 模块：源码虽未直接 import，当前没有独立删除后的完整驱动/RDP/DPI 验证证据，本轮只裁已经确认无调用且无动态依赖的 QtPdf+PDF imageformat 插件。

## 复现入口

`runtime_monitor.py` 采样正式 EXE/源码代理/服务端的进程树 CPU、WorkingSet、Private、线程、句柄、TCP 与隔离残留；`scheduler_probe.py` 记录真实端口池 `sweep`；`worker_wait_probe.py` 对 git 保存的 `e8e518e` 基线与当前实现做同环境 12 秒实测；`status_digest_probe.py` 统计三周期下载/元数据/force；`analyze_bundle.py` 读取归档；`source_probe.py` 的 `ADBTOOL_PROBE_VARIANT=baseline` 可配对重跑旧 Worker。正式命令、最终测试数、EXE/服务器 zip 大小与发布摘要见任务最终核验记录。
