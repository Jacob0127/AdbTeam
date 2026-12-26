# 服务端直接更新调查与验证记录

## v1.1.38：已验证摘要缓存与资源边界

- 管理端 `RemoteServerStatusCache` 每次 TTL 到期仍各请求一次 Gitee/GitHub 元数据，并继续执行原有来源、数值版本、同版 Gitee 优先、单源回退和双源未知规则。只有清单/API 仍然成功时，才会查询该管理器自己的 `VerifiedPackageCache`。
- 缓存键是不可变四元组 `(source, version, size, sha256)`，条目只保存 `VerifiedPackageSummary(version, sha256, size)`。只有已完成真实整包下载、长度/摘要、ZIP CRC/安全边界、四个固定文件和包内 `RELEASE` 验证的结果才能写入；最多 32 条，RLock 保护、LRU 淘汰。缓存不含 zip 字节、可执行文件、URL、API 响应或任何 token。
- 元数据摘要完全未变时，后续周期不再下载/散列/解压同一公开包。源、版本、大小或 SHA-256 变化立即 miss；缺记录、上一轮失败、双源元数据失败仍走真实包校验或显示未知，不会仅凭旧记录标“最新”。令牌轮换仍会进入新一轮 API 请求头，但不会成为缓存键或值，也不会在日志/缓存 repr 出现。
- `refresh_async(force=True)` 及“刷新状态”的强制策略会传给默认解析器，绕过摘要查找并重新下载校验。如果旧刷新在途又到达 force，会合并为完成后的一轮强制验证，不并行叠加状态线程或下载。自定义测试解析器仍保留原无参数调用接口。
- `test_lightweight.py` 的 4 项缓存测试和既有远端状态测试覆盖：三轮同摘要 6→2 次包下载、元数据仍 6 次；三轮 force 仍 6 次完整下载；同版本不同摘要、新版本、不同源、双源失败、令牌轮换隔离、不可变/有界 LRU，以及管理器 force 传递。内存公开源替身的下载量 2,826→942 B 只表示请求计数和不等长测试包，不冒充真实公网吞吐。
- 管理端每 60 秒 timer 与 300 秒 TTL、单刷新线程/双源线程池、force rerun 合并语义均保留；本次未把缓存内容持久化到磁盘。完整资源/网络 A/B 和限制见 `LIGHTWEIGHT_AB.md`。

## v1.1.37：管理端服务状态“远端最新”修复

### 根因（v1.1.36 旧逻辑）

- `team_admin.py` 的 `latest_server_release()`（旧版 67–84 行）先读取管理端程序同目录、源码 `dist` 或当前 `dist` 中本地 `adb-team-server.zip` 的 `team_service.py` → `RELEASE`，读取失败则返回管理端 `APP_VERSION`。它没有访问 Gitee/GitHub，也没有校验公开发布摘要。
- `service_version_label()`（旧版 98–107 行）使用同一个本地值作为“latest”：`release == latest` 就输出“最新”，其余一律“可更新”。`service_needs_update()`（旧版 87–95 行）也以本地值且用 `release != latest` 判断，连高于远端的版本也会被算作可更新。
- 表格、指标和详情（旧版 1795–1844、1936–1939 行）在 `remote_server_release` 为空时回退到上述本地函数；`prepared_server_package()` 只有在一次远端下载成功后才写入它，显式 local 还会清空它。因此本地旧 zip 为 1.1.35、管理端/旧包为 1.1.35，或上次下载过 1.1.35 时，SSH 实际读到的已安装 v1.1.35 就与本地基准相等，被错误标成“最新”，即使公开仓库已发布 v1.1.36/v1.1.37。

### 新设计与行为

- `team_server_update.py` `resolve_server_status()` 是管理端状态的唯一远端版本来源。它并行调用既有 `resolve_gitee_release()` / `resolve_github_release()` 与 `download_server_release()`，对每个来源核对受信任清单/API、地址、大小、SHA-256、ZIP 完整性/安全边界和真实包内 `RELEASE`；临时包校验后立即清理。只有这些步骤全部通过的真实版本才进入候选。
- 候选选择复用 `_select_latest_release()`：数值分段更高者胜出，数值相同固定选 Gitee，单源失败采用另一源，双源失败返回没有 `release` 的 `RemoteServerStatus`。该函数只读公开发布，不查询本地 zip、管理端 `APP_VERSION`、旧缓存或 `server_update_source`。
- `RemoteServerStatusCache` 在守护线程中运行解析器；GUI 线程只读取缓存。窗口启动后后台刷新，之后定时检查过期；成功结果最多保留 300 秒，过期立即失效并在后台重查。只要开始刷新，旧“最新”立即移除并显示“正在核对远端…”。手动“刷新状态”会强制绕过缓存；若强制刷新到达时已有请求运行，完成后自动再查一次。解析器使用 8 秒元数据、15 秒包下载超时，两源并行，不占用 SSH 状态池或 GUI 事件循环。
- `team_admin.py` 的 `service_version_presentation()` 是纯映射接缝：已安装版本沿用 `service_snapshot()` → `team_service.py --json status` 的 SSH `release`；分别产生 `v1.1.35 · 可更新至 v1.1.37`（琥珀）、`v1.1.37 · 最新`（绿，仅数值相等）、`v1.1.38 · 高于远端 v1.1.37`（蓝，不算可更新）、`v1.1.35 · 远端未知`（橙，双源失败/过期未核对）和 `已装版本未上报 · 远端 v1.1.37`（灰蓝，无法比较时不推断可更新）。`ServiceItemDelegate` 按独立 kind 绘制颜色，不再靠字符串里是否含“最新/可更新”猜状态。
- 工具提示显示当前已安装版本、采用的远端来源、实际核对结果（如 `Gitee release-assets v1.1.37；GitHub v1.1.36` 或 `GitHub 失败`），双源失败时明确写“未知/无法获取”及不会用本地 zip/客户端版本/旧缓存代替。详情对话框共用同一映射。
- `server_update_source` 的 `auto`/`gitee`/`github`/`url`/`local` 更新行为保持原样；它只决定“更新服务端”选用哪个包。状态列始终同时比较两公开来源，所以显式 local 或残留旧 zip 不会污染“远端最新”；实际点击更新仍按所配置来源执行。

### v1.1.37 自动化覆盖

`test_team.py` 新增并运行：两源真实包校验及摘要/大小/超时核对；Gitee/GitHub 版本不同时双向选更高者、同版本及数值等价版本固定选 Gitee、1.1.10 > 1.1.9；单源失败回退；双源失败返回未知且不查询本地旧 zip；清单版本与包内 `RELEASE` 不一致时拒绝该源、双源都虚假时仍为未知；GitHub API 失败时经可信清单回退；版本比较边界；已装 1.1.35 对远端 1.1.36/1.1.37 均显示目标且不为最新、等于才最新、领先/非法/未上报/失败/待核对映射；缓存 TTL、强制刷新、过期重查、新版本变化、同线程防重入；阻塞解析器下 GUI 定时器仍响应、刷新中不显示旧最新、强制策略与显式更新源隔离；显式 local + 双源失败 + 本地旧 zip 的 GUI 结果仍为“远端未知”。

调查基线：提交 `e589513e66958a6a396cb7ceebe7f93f113f8016`（`v1.1.35`），2026-12-26。以下旧代码行号均指这个基线。

## 基线调查结论

负责人描述的“必须本地有 zip”对应的是 **Windows 管理端**：`AdbForwardAdmin.exe` 点击“更新服务端”时，只查找本机的 `adb-team-server.zip`，找不到就停止操作。服务器本身在基线中并不预置 zip；管理端校验本机 zip 后，通过 SFTP 上传到服务目录，再由远端脚本替换文件。

Gitee 和 GitHub 在基线中都已经**分发**服务端 zip，但**没有为服务端更新器提供直接下载、校验和更新路径**。已有的 Gitee 优先/GitHub 回退逻辑属于 Windows 客户端自身升级（`team_update.py:22-27,198-220`），入口是 `AdbForwardTeam.exe`/`AdbForwardAdmin.exe` 的自身更新，不处理 Linux 服务端的四个文件。

| 阶段 | 基线证据 | 实际行为 |
|---|---|---|
| 产生 | `.github/workflows/release.yml:3-6,41-46` | 推送 `v*` 标签后，在 Windows runner 构建 EXE，并以 `python -m zipfile -c` 生成只含 `team_server.py`、`team_service.py`、`ai_adb.py`、`README.md` 的 `dist/adb-team-server.zip` |
| GitHub 清单 | `release_manifest.py:10,40-55`；`.github/workflows/release.yml:61-67` | `ASSETS` 只有两个 EXE；`update.json` 只记录客户端文件，没有服务端 zip 的摘要或大小 |
| GitHub 分发 | `.github/workflows/release.yml:69-82` | `gh release create` 上传两个 EXE、`adb-team-server.zip`、`update.json`，并标记 latest |
| Gitee 分发 | `publish_gitee_assets.py:14-16,42,88-97` | 发布脚本把同一个服务端 zip 复制到孤立的 `release-assets` 分支；两个 EXE 被切成 `.partNNN` 并逐片登记摘要，服务端 zip 只被复制和 `git add`，没有写入 `update.json` |
| 管理端选择本机包 | `team_admin.py:47-56,1527-1539` | 只检查 EXE 同目录、源码旁 `dist`、当前目录 `dist` 的 `adb-team-server.zip`；缺失时提示“请把它放在管理端 EXE 同目录后重试” |
| 管理端确认与上传 | `team_admin.py:1541-1574,1581-1599`；`team_link.py:381-435` | 确认后再次校验本机 zip，经 Paramiko SFTP 上传到远端服务目录，再执行内嵌的 `REMOTE_UPDATE_PACKAGE` |
| 校验与替换 | `team_link.py:243-290,293-378` | 校验四个固定文件名、大小、路径、ZIP CRC 和解压总量；远端停止旧服务、复制备份、逐文件 `os.replace`，启动失败则恢复旧文件 |
| 手动部署 | `README.md:55-67,89-98` | 文档要求下载后 `scp` zip 再解压启动；管理端使用说明第 7 条明确要求把 zip 放到管理端同目录 |
| 版本来源 | `team_service.py:18-19` | 服务端发布版本来自包内 `team_service.py` 的 `RELEASE = "1.1.35"`，管理端原来只能从本地 zip 或 `APP_VERSION` 推断 |

因此，基线真实限制是“管理端必须能从磁盘读到 zip”；并不是远端 Linux 目录必须先放 zip。修复后管理端仍经 SSH 上传验证过的包，但包可以直接由管理端从公开 Gitee/GitHub 获取，服务器不需要外网、Python 更新器或预先放置的 zip。

## 566bc24 初版问题的根因与修正

`566bc24` 虽然加入了远端下载，但默认 `auto` 仍有两处不符合后续明确口径：

- `team_admin.prepared_server_package()` 在 `auto` 下先查找管理端本机 zip，存在就直接使用，只有缺失时才访问远端。这会让管理端残留的旧包抢占 Gitee/GitHub 的最新发布。
- `team_server_update.resolve_server_release("auto")` 只按“Gitee 先、失败才看 GitHub”的顺序返回第一个成功源，没有同时比较两端最新版本；两源版本不同时，Gitee 即使较旧也会被采用。

本次修正把默认路径统一为**远端最新优先**：

- GUI 与 CLI 的 `auto` 都不读取本地 zip。`auto` 同时解析 Gitee 与 GitHub 的最新可校验发布；两端均可用时按数字分段比较版本，选数值更高者，数值相同的版本固定优先 Gitee；一端失败时采用另一端。两端都失败就返回错误并保留旧服务，绝不静默回退本地。
- 本机 zip 仅在显式选择时可用：管理端配置 `server_update_source=local`，或 CLI `--source local`。本地包仍核对四个固定文件、路径/重复条目/ZIP CRC、有效 `RELEASE` 与可选期望版本；`auto`、`gitee`、`github`、`url` 均不会读取它。
- 显式 `gitee`、`github`、`url` 模式保留。期望版本现在对 `auto`、`gitee`、`github`、`local` 和直链模式都生效：既核对选中的远端版本，也核对下载包内的 `RELEASE`，任一项不一致即中止，不进入 SSH 更新。
- 管理端“更新服务端”提示、本地缺失提示、README 与 CLI 帮助均明确写出“远端最新优先，本地仅显式离线”；配置清洗继续接受五个来源值并把缺失/非法值归一为 `auto`。

## 修复内容

- `team_server_update.py`：`auto` 查询并比较 Gitee `release-assets` 与 GitHub latest Release 的最新可校验发布，按数值版本选择更高者，同版本优先 Gitee；单源失败采用另一源，两源全失败清晰报错。显式 `gitee`、`github`、带固定 SHA-256 的 `url` 保留；新增显式 `local` CLI。远端包下载到私有临时目录，核对来源、版本、大小、SHA-256、ZIP CRC、四个固定文件边界、`RELEASE` 与期望版本后才返回可上传包。
- `team_admin.py`：默认 `auto` 完全忽略本地 zip，只从上述远端最新选择结果下载；只有 `server_update_source=local` 才使用本机包。`gitee`、`github`、`url` 可强制指定远端；确认框显示来源、版本、地址和 SHA-256；支持批量/单台和部署目录流程，并在所有 SSH 工作结束后清理临时包。
- `team_config.py`：在 `admin-settings.json` 中持久化更新源、直链、SHA-256 和期望版本，并清洗非法/控制字符值。
- `team_link.py`：校验增加重复条目、绝对路径/回溯路径、NUL、加密条目和包内版本；远端脚本增加独占锁、唯一备份名、替换前完整校验，以及失败时原子恢复旧文件和旧服务。
- `release_manifest.py` 与 `publish_gitee_assets.py`：以后生成的 GitHub/Gitee `update.json` 都携带 `server_package` 的 URL、大小、SHA-256。
- `README.md`：补充 GUI、JSON 配置、CLI、可选令牌、校验、失败回滚、限制与排障说明。

### 可靠性与兼容性

- 已有 v1.1.35 清单没有 `server_package`。Gitee 路径从公开 Contents API 的 base64 内容计算摘要，再与 raw 下载交叉校验；GitHub 路径优先读取 API 的 `digest`，匿名 API 限额时回退最新清单和已核实的 v1.1.35 固定 SHA-256/大小。未来版本必须由清单提供摘要，否则拒绝。
- 托管地址固定到公开仓库；重定向仅允许 `gitee.com`/`raw.giteeusercontent.com` 和 `github.com`/GitHub Release 资产 CDN 的 HTTPS 地址，拒绝 HTTP、跨源、userinfo 和 fragment。自定义 `url` 必须同时给出可信 SHA-256。
- 元数据默认 20 秒、包默认 60 秒超时；清单 256 KiB、GitHub API 512 KiB、Gitee base64 API 约 28 MiB、压缩包 20 MiB、解压后 100 MiB 上限。响应流、`Content-Length`、期望大小和摘要均核对。
- 令牌只从 `GITHUB_TOKEN`/`GH_TOKEN`、`GITEE_TOKEN` 环境变量进入对应 API 的请求头；日志 URL 去掉查询串，不记录令牌，令牌不进入配置或上传给的远端脚本。
- 远端 `.adb-team-update.lock` 使用 Linux `flock`/Windows `msvcrt` 非阻塞独占锁；备份目录带时间与 PID，替换前已有完整副本；替换或启动失败会恢复旧文件并重启旧服务。更新运行中服务仍会短暂中断转发。

## 自动化与实测结果

最终命令均在任务专用工作树执行：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
py test_team.py
py -m compileall -q .
py -m pip check
py -m PyInstaller --noconfirm --log-level WARN AdbForwardAdmin.spec
py -m PyInstaller --noconfirm --log-level WARN AdbForwardTeam.spec
```

- 基线回归：`Ran 46 tests ... OK (skipped=1)`。
- 最终回归：`Ran 60 tests in 12.461s ... OK (skipped=1)`。唯一跳过项是要求 `TEAM_TEST_ADB=1` 且有真实 `adb` 的 `test_real_adb`。
- 新测试覆盖：GUI `auto` 在有本地 zip 时仍下载远端；CLI `auto` 在本地 zip 存在时仍只解析远端，远端全失败时退出码 1 且不生成包；CLI `local` 可校验/导出本地包并拒绝不符的期望版本；Gitee 与 GitHub 数值版本不同时双向验证选更高者（含 `1.1.10 > 1.1.9`），同版本固定选 Gitee；任一源失败时使用另一远端源；`auto`/`gitee`/`github` 均拒绝与期望版本不符的更新源；下载包内 `RELEASE` 与清单版本不符时拒绝；显式 `gitee`、`github`、`url` 保持有效。既有远端摘要/来源/重定向边界、旧清单校验、失败不替换运行服务、并发锁、管理端更新与配置清洗测试全部保留。
- `compileall` 通过；`pip check` 输出 `No broken requirements found.`；仓库未配置 Ruff，环境也未安装，故以编译、完整测试和 `git diff --check` 作静态检查。
- PyInstaller 成功生成并冒烟：`AdbForwardAdmin.exe` 43,455,775 字节、`AdbForwardTeam.exe` 43,490,333 字节；两者以工作流相同的清理环境运行 `--self-test`，退出码均为 0。

本机对真实公开发布源做了只读下载探测（未上传 Release、未推送 `release-assets`、未部署外部服务器）：

- Gitee 最新 `update.json` 为 `1.1.35` 且没有 `server_package`；`adb-team-server.zip` 原始大小 20,785，Contents API 计算及 raw 交叉校验的 SHA-256 为 `29fb640cd4ddb9dbabb88019e08431ccac56f60ccaf9cee847c1e0a6a37a5dfb`。真实 `py team_server_update.py --source gitee` 成功下载并校验，临时目录自动清理。
- GitHub 最新 `update.json` 也为 `1.1.35` 且没有 `server_package`；GitHub API 匿名访问返回 `HTTP 403`，按设计读取公开 latest 清单并使用已核实的固定摘要，真实 `py team_server_update.py --source github` 成功下载并校验为同版本、大小 20,503、SHA-256 `50594acebf477e8ec7cfa715fe226a7bb429e25b13df655bc83f9c6a6dda8fda`。
- 真实 `py team_server_update.py --source auto` 同时查询两源：日志显示 GitHub API 403 后回退公开清单及固定摘要，Gitee 也已取得可校验最新发布；两端都为 `1.1.35`，按确定性规则选择 Gitee 并完成下载/摘要/`RELEASE` 校验，结果为大小 20,785、SHA-256 `29fb640cd4ddb9dbabb88019e08431ccac56f60ccaf9cee847c1e0a6a37a5dfb`。显式 `--source url` 使用同一 Gitee 直链与摘要并带 `--version 1.1.35`，也成功校验。以上均只读下载公开产物，没有发布、打标签、部署或修改外部仓库。

## 未在本机验证的部分

- 没有连接或改动真实外部服务器，未执行外部破坏性更新；SSH/SFTP 编排由既有 mock/集成测试覆盖，远端替换脚本在隔离临时目录中真实通过子进程执行。
- 当前主机是 Windows，远端脚本的 Windows 锁分支、回滚和启动失败恢复已真实运行；Linux 的 `fcntl.flock` 分支未在 Linux 主机执行。
- 未登录 Gitee/GitHub 账号验证高额度/私有访问，也未执行发布脚本向 `release-assets` 推送（任务明确要求不上传 Release 或改远端发布分支）；令牌请求头与日志脱敏由自动化测试覆盖。
