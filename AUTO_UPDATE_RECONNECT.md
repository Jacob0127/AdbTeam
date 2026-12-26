# 客户端/管理端自动更新与断联恢复设计

本分支基线是已发布的 v1.1.37（提交 0adf39edea52a4643033f5dc5b070e74170bc7eb）。功能分支不修改 version.py，不创建标签、Release 或 Gitee 发布资产。服务端 team_server.py 没有改动：它已有的私有 resume 凭据、端口占用拒绝和服务重启语义足以支撑客户端恢复。

上述是功能开发分支 `0816ebe` 的历史边界。集成分支保留该提交及完整历史，由 v1.1.38 统一发布；集成版同时修改客户端空闲 Worker 和服务端端口池唤醒，功能验收仍以本文的窗口、倒计时、退避、取消和恢复语义为准，资源前后数字见 `LIGHTWEIGHT_AB.md`。

## 共享自动更新状态机

team_auto_update.py 是 client 和 admin 共用的纯状态/调度层，两个 MainWindow 都通过 team_update.UpdateCoordinator 接入。

- 本地窗口与日期都来自同一时区的 aware datetime。窗口为 02:00 <= hour < 04:00，比较使用日期而不是“上次时间 + 86400 秒”。
- automatic_check_due(now, state) 是唯一的到期判断。next_automatic_wake(now, state) 返回窗口内即时补检时点，或未来一个本地 02:00。DailyUpdateScheduler 只创建一个 single-shot QTimer，并在到期时用新的本地当前时间重算下一次间隔。
- 实际检查在开始时写入 checked_date=当天，所以同日再次启动、重复 timer 回调或手动检查与自动检查重叠时都不会再发第二次自动请求。一次自动检查失败也会把 defer_until 设为次日，正常情况下后续定时器直接指向次日 02:00。
- 推迟只保存日期。次日 02:00 的资格检查接受 defer_until == today；晚于 today 才阻止。应用在已错过窗口的时间恢复时不会用 defer 或 checked 状态强行补检。
- 自动结果记录为 checking/up_to_date/new_version/check_failed/update_failed/installed/deferred，另有 last_version 便于排障。字段不包含倒计时、进度、重试次数或时间戳，避免高频写入。
- AutoUpdateStateStore 用同目录临时文件、flush/fsync、os.replace 原子替换。损坏 JSON、旧 schema、非本地日期和无效结果均回落默认值，不会抛异常阻止应用启动。

UpdateCoordinator 是所有 UI 生命周期的入口：

1. automatic_check 只在 DailyUpdateScheduler.due 到达后调用；auto_check/manual_check/prompt/downloading/installing 任一阶段会拒绝另一个检查或更新。
2. UpdateChecker 仍执行 team_update.check_for_update 的 Gitee 优先、GitHub 版本页与 latest/download 回退及完整校验规则。协调器不构造远端版本，也不读取本地 zip 冒充新版本。
3. 只有 available 信号才创建 UpdateDialog。无新版本自动检查完全静默；手动检查给出一次已是最新提示。
4. “立即更新”、倒计时归零和手动结果都汇入同一个 UpdateDialog.start_download -> UpdateChecker.download -> SHA-256 验证 -> launch_installer 路径。
5. “明天再提醒”或失败只结束当前提示，不在本进程循环；状态先落盘，之后通过 reschedule 把唯一每日 timer 指向下一次允许的窗口。
6. close/退出会停止每日 timer、停止提示的两个 timer 并销毁提示；安装器成功启动前会取消重连和会话线程，再退出旧进程让替换脚本重启新版本。

UpdateDialog 有两个用途不同的 QTimer：一个仅在实际可见时每 250 ms 刷新文字，另一个是到绝对截止时间的 single-shot deadline。标题栏关闭或 Esc 只隐藏窗口并停止刷新 timer，deadline 保留；达到截止时间仍调用同一个下载流程。选择“明天再提醒”、开始下载、安装、退出会停止 deadline。两个按钮都关闭 autoDefault/default，因此 Enter 不会意外触发立即更新。

倒计时配置是 options.update_countdown_seconds，默认 60，合法区间 15–300。客户端在设置对话框编辑；管理端编辑 admin-settings.json。normalize_config 同时保留旧平面 client.json 中的 options，避免老配置被迁移时丢失倒计时；normalize_admin_settings 将非法或非整数输入回退 60，越界数值夹到边界。

## 意外断联与单 QTimer 恢复

基线 Worker 在自身线程中用 stop.wait(2**failures) 重试，达到 4 次前没有可取消的等待状态，并且 SSH 登录/状态请求失败可能绕过原 lease 回退分支。现在一条 Worker 只负责一次连接/恢复尝试：成功且持有 lease 后继续运行原隧道；意外失败时把 lease、serial 和原因交给主事件循环，线程自己退出。

ReconnectScheduler 是每个客户端进程一个对象、一个 single-shot QTimer。它按 endpoint 保存唯一 entry。正常稳定或一次尝试正在线程内运行时 timer 停止；只有失败结果才安排下一毫秒数。多个 server 共享此 timer，并按最早 due 的 entry 唤醒。重复 interrupted、重复 timer 触发和手动切换都不会创建第二个 timer 或并行 Worker；on_reconnect_due 在 Worker 尚未退出/停止时也拒绝重叠尝试。

名义延迟由 ReconnectPolicy 生成：base=3 秒，按 2 的幂递增并硬封顶 30 秒，最多 6 次。jitter 为正负 15%，最终结果仍封顶 30 秒。因此名义序列是 3、6、12、24、30、30 秒，第一次实际在 2.55–3.45 秒之间；排队等待约 90–112 秒上限，另加不可达网络的单次登录/状态超时。第 6 次失败后 entry 被删除、timer 停止，没有后台任务保留。

同一主机上的普通断网优先 link.attach(original_port, resume=private_token)，保持同一用户名、端口和当前 lease。只有服务端明确回答“原转发已结束或已被接管”时才说明内存 token 已消失：这通常意味着服务进程更新/重启。此时先非强制请求原端口；若它仍空闲，沿用原端口；若已由他人占用，再用 port=None 走原有空闲端口分配。若错误是无法连接服务，则保留 token 等下一次，不贸然转成新租约。服务端的正常 attach 会拒绝占用冲突和同名重复，所以回退不会抢占或产生并存连接。

恢复路径的取消矩阵：

| 用户事件 | 处理 |
|---|---|
| 点击“断开转发”或“取消自动重连” | 立即清 scheduler entry、停止在途 Worker、隐藏等待文案，不安排后续 |
| 退出登录或退出程序 | 停止 Worker；退出前 cancel_all，手动 release 会删除服务端 previous token；done 不重新进入恢复 |
| 单服务器模式切换，或多服务器模式下切走一个正在恢复的 server | 显式取消该 endpoint；多服务器中其他健康会话保持 |
| 删除 server 配置（单个或批量，仅处于恢复态） | 先取消并停止在途 Worker，再移除 profile/session；迟到信号因 generation 不匹配被忽略 |
| 修改 host/user/API 端口、SSH 端口、密码、私钥或保存凭据选项 | 恢复态先取消；稳定连接仍遵守原界面“使用中不可改 endpoint”的保护 |
| 更新安装/应用退出 | cancel_all + 停止所有 Worker，旧进程退出，新进程不会复活旧会话 |
| 端口被同事强制接管，或恢复时认证/主机指纹永久失败 | scheduler 立即终止，不发后续 timer；界面保留原因并进入“手动重连” |

达到上限或不可重试后，reconnect_exhausted 使主按钮变成“手动重连”。用户手动点击才会清除 exhausted 并走全新登录流程。等待期间主按钮为“取消自动重连”，所以等待/重试/成功之间的状态不靠弹窗轰炸，只在主动作栏、侧栏行和托盘 tooltip 更新。

## 资源与可测试性

- 每日调度：每个应用一个长期 single-shot QTimer。无新版本时没有倒计时 timer；只有新版本弹窗存在时才创建 tick/deadline，隐藏后 tick 停止。
- 重连与 Worker：每个客户端进程一个 single-shot QTimer；稳定时 inactive，正在尝试时不启动重复 timer，达到上限后清空 entries。自动调度没有 sleep/wait 重试、没有秒级扫描所有 session、没有每会话常驻 reconnect 线程。网络隧道本身仍沿用每个已连接 session 一个 Worker；在途恢复 Worker 结束后失败即退出。v1.1.38 在 Worker 尚无 live control 时不调用空 tick，直接阻塞到下一次 3 秒 `/status`；用户命令写入队列立即唤醒，`stop.set()` 写入取消令牌立即结束等待。只有真实 control 已连接时才维持 250 ms 的非阻塞 `recv_ready` 轮询，数据仍由独立阻塞转发线程搬运。
- 正常连接期间不新增网络探测：继续使用原有 5 秒控制 ping 和 3 秒 /status；ReconnectScheduler 只有收到意外中断事件才开始计时。
- DailyUpdateScheduler 和 ReconnectScheduler 都注入 clock 与 timer_factory；测试用 ManualClock/FakeTimer 手工推进到期时间，不真实睡眠。UpdateDialog 注入 monotonic clock，测试通过推进时钟直接触发归零。

## 验证入口

test_features.py 由 test_team.py 导入执行，新增的确定性覆盖包括：

- 01:59:59、02:00、03:59:59、04:00 边界；窗口内启动补检；同日重复唤醒不重复；睡眠跨入窗口补检、错过窗口不补；推迟次日窗口；损坏/旧状态与最小字段；两端倒计时清洗。
- 无新版本不弹；新版本只建一个提示；重复完成信号与手动检查不重复远端请求；倒计时归零与立即更新走下载/安装；关闭后 tick 停止而 deadline 仍触发；推迟、自动检查/下载/启动失败一次并次日重试；退出取消 timer。
- 退避名义序列、抖动边界、单 timer 多会话、重复 begin/handle_timer 去重、在途期间不轮询、恢复/取消停表、上限停止；恢复 token 成功、token 消失后同端口、原端口占用后的新分配；客户端主动断开/修改凭据/删除/切换/退出路径；手动接管终止和手动恢复。
- Integration.test_worker_restore_survives_local_service_restart 在本机关闭并重建 TeamServer 后验证：新 Pool 已丢旧 resume token，Worker 回退普通 attach 后仍取得原端口，服务端只有一个 owner，新 lease token 与旧 token 不同。全部 SSH/端口都在 127.0.0.1 临时实例，不访问外部服务器。

## 功能分支历史核验

- 测试环境：Windows PowerShell、Python 3.14.6、PyQt6 6.10.2、Paramiko 5.1.0、PyInstaller 6.22.3，QT_QPA_PLATFORM=offscreen。
- python test_team.py：91 项，90 项通过，1 项跳过；跳过项仅为需要本机 ADB 与 TEAM_TEST_ADB=1 的既有真实设备用例。新增 23 项 test_features 用例与 1 项本机 TeamServer 重启集成用例均通过。
- python -m compileall -q .：退出 0；python -m pip check：No broken requirements found；git diff --check：退出 0。
- 源程序 team_client.py --self-test 与 team_admin.py --self-test：均退出 0。
- python -m PyInstaller --noconfirm AdbForwardTeam.spec 与 AdbForwardAdmin.spec：均构建成功。产物分别为 dist/AdbForwardTeam.exe（44,057,156 字节）与 dist/AdbForwardAdmin.exe（44,017,053 字节）。
- 清理 _MEIPASS、PYTHONHOME、PYTHONPATH、TCL_LIBRARY、TK_LIBRARY 后运行两个打包 EXE 的 --self-test：均退出 0。自检同时核对通过 UpdateCoordinator 构造了更新按钮。

后续集成 worker 应在统一轻量化改动后重新运行同一测试/构建命令，并以其集成工作树结果为准。

## v1.1.38 集成核验

- 默认自动检查窗口始终为本地 02:00–04:00；60 秒为默认的弹窗倒计时，可配置范围 15–300 秒，只影响提示文字/截止时间，不是自动检查间隔。若用户没有点击“立即更新”，截止时仍只进入原有下载/SHA 校验/安装路径。
- 重连名义序列仍是 3、6、12、24、30、30 秒，±15% jitter 且最终不超过 30 秒，最多 6 次；稳定、等待、在途、取消、上限、认证/指纹/接管终止和恢复凭据丢失后的原端口/新端口回退语义均保持。只有一个 ReconnectScheduler QTimer，不因轮询产生重复尝试。
- 完整套件 `python test_team.py` 最终为 103 项：102 项通过，1 项跳过；唯一跳过项仍只在显式 `TEAM_TEST_ADB=1` 且具备本机 ADB 时运行。原 91 项（含 23 项自动更新/重连与真实本机重启集成）全部保留，新增 12 项轻量化回归；两个正式打包 EXE 也在干净环境通过 `--self-test`，具体版本号、大小、摘要、资源 A/B 和发布结果以最终报告及 `LIGHTWEIGHT_AB.md` 为准。
