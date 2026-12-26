# 服务端直接更新调查与验证记录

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

## 修复内容

- 新增 `team_server_update.py`：解析 Gitee `release-assets`、GitHub latest Release 或带固定摘要的 Gitee/GitHub HTTPS 直链；下载到私有临时目录；核对来源、版本、大小、SHA-256、ZIP CRC、四个文件边界和 `RELEASE` 后才返回可上传包。
- `team_admin.py`：默认 `auto` 仍优先本地 zip（兼容旧流程）；本地不存在时自动下载远端包。`gitee`、`github`、`url` 可强制远端；确认框显示来源、版本、地址和 SHA-256；支持批量/单台和部署目录流程，并在所有 SSH 工作结束后清理临时包。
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
- 最终回归：`Ran 54 tests in 13.319s ... OK (skipped=1)`。唯一跳过项是要求 `TEAM_TEST_ADB=1` 且有真实 `adb` 的 `test_real_adb`。
- 新测试覆盖：Gitee 成功下载并用内嵌远端脚本实际替换临时服务目录；Gitee 失败回退 GitHub API 且令牌只在 API 头；Gitee 旧清单 Contents API 校验；GitHub 旧清单在 API 失败时使用固定摘要；SHA 错、截断、HTML 响应、伪 ZIP、断网均不替换运行中的旧目录；路径、重复条目和重定向边界；两个真实子进程并发更新时第二者被锁拒绝；发布清单服务端摘要；管理端无本地包的更新确认；配置清洗。原有本地 zip/默认用法测试继续通过。
- `compileall` 通过；`pip check` 输出 `No broken requirements found.`；仓库未配置 Ruff，环境也未安装，故以编译、完整测试和 `git diff --check` 作静态检查。
- PyInstaller 成功生成并冒烟：`AdbForwardAdmin.exe` 43,452,697 字节、`AdbForwardTeam.exe` 43,490,448 字节；两者以工作流相同的清理环境运行 `--self-test`，退出码均为 0。

本机对真实公开发布源做了只读下载探测（未上传 Release、未推送 `release-assets`、未部署外部服务器）：

- Gitee `update.json` 为 `1.1.35` 且没有 `server_package`；`adb-team-server.zip` 原始大小 20,785，Contents API 计算及 raw 交叉校验的 SHA-256 为 `29fb640cd4ddb9dbabb88019e08431ccac56f60ccaf9cee847c1e0a6a37a5dfb`。`py team_server_update.py --source auto` 成功识别 Gitee 并校验；带 `--output` 导出文件的摘要和大小相同，下载临时目录无残留。
- GitHub 最新 `update.json` 也为 `1.1.35` 且没有 `server_package`；GitHub API 返回资产大小 20,503、`digest=sha256:50594acebf477e8ec7cfa715fe226a7bb429e25b13df655bc83f9c6a6dda8fda`。随后真实 CLI 探测遇到匿名 GitHub API `HTTP 403`，按设计读取公开 latest 清单并使用已核实的固定摘要，从 GitHub Release 成功下载并校验为同一大小和摘要。

## 未在本机验证的部分

- 没有连接或改动真实外部服务器，未执行外部破坏性更新；SSH/SFTP 编排由既有 mock/集成测试覆盖，远端替换脚本在隔离临时目录中真实通过子进程执行。
- 当前主机是 Windows，远端脚本的 Windows 锁分支、回滚和启动失败恢复已真实运行；Linux 的 `fcntl.flock` 分支未在 Linux 主机执行。
- 未登录 Gitee/GitHub 账号验证高额度/私有访问，也未执行发布脚本向 `release-assets` 推送（任务明确要求不上传 Release 或改远端发布分支）；令牌请求头与日志脱敏由自动化测试覆盖。
