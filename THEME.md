# ADB Team v1.1.39 深色系统可读性说明

本修复只涉及 ADB Team 的 Windows 客户端 AdbForwardTeam 与管理端 AdbForwardAdmin。两端共用 `theme.py` 的应用级 Qt palette、语义色 token 和对比度算法；Linux 服务端只同步版本号，不改变转发、安全、自动更新或重连语义。

## 根因

应用在创建窗口前把 Qt 样式设为 Fusion，但没有覆盖 Windows 提供给应用的 palette。Windows 为深色时，原生 Qt palette 的 `WindowText/Text/ButtonText` 是白色；即使 QSS 把大量区域画成浅色，主程序与第三方的业务逻辑并不一致：

- “更新提示” `UpdateDialog` 只写了部分控件颜色。`QPushButton` 没有设置 `color`，`ButtonText` 仍是 `#ffffff`，所以“明天再提醒”按钮是白字白底（1.00:1）；`QProgressBar` 的 `Text` 也是白色，落在 `#e6edf6` 轨道上只有 1.18:1；主按钮禁用态 `#e8eef7/#9bb6e5` 只有 1.76:1。
- 以主窗口为父级的 `QMessageBox` 与 `QInputDialog` 继承了父窗口 QSS 的通用文字色 `#243449`，但顶层窗口背景继续取原生深色 palette 的 `Window=#1e1e1e`。主要说明和标签因此是暗字暗底，仅 **1.32:1**；按钮则常呈另一种颜色，界面内部不一致。
- 客户端与管理端普通表格、菜单和登录框在正常态采样中仍能画出深色字形。它们不是本次主要的“看不见”证据，但状态胶囊、禁用按钮、辅助提示和占位文字原本有低于目标值的配色，已随统一 token 一并提高，避免修好深色系统却留下浅色可读性缺口。

这不是单一“深色主题颜色猜错”：同一个系统 palette 同时影响了角色型控件（按钮、进度条）和原生子对话框的窗口角色。因此修复放在应用 palette，而不是继续给每个局部样式打补丁。

## 修复

- `theme.py` 的 `apply_application_theme(app)` 安装 Fusion 后，把 Active/Inactive/Disabled 的 Window、WindowText、Base、Text、Button、ButtonText、Highlight、Tooltip、Placeholder、Link 等角色统一设置为品牌浅色界面。即使 Windows 提供深色 palette，品牌界面仍保持浅色表面和清晰深字；两侧的标题栏等原生外框继续由 Windows 自己绘制。
- 同一 palette 对象保存为应用的 `_adbtool_palette_guard`。Windows 运行期间发出 `QStyleHints.colorSchemeChanged` 时，guard 立即重新应用品牌角色，不需要重启客户端或管理端；测试也覆盖了信号触发的恢复。
- 客户端、管理端、管理员登录/初始化对话框、自动更新提示都在构造时调用该入口，独立实例也不会遗漏。客户端与管理端的普通输入框、禁用态和按钮另外显式设置可访问颜色，作为双重保险。
- 状态胶囊、版本胶囊、状态圆点、管理端指标色条共享 `BRAND_COLORS`/`TONES`。错误、警告、提示、选择、悬停、按下、工具提示、日志、父级弹窗和输入框均由语义 token 或可访问的 Qt palette 角色提供前景/背景配对。
- 进度条不再由 Fusion 在“蓝色已完成段 + 浅色未完成段”上绘制一组无法同时满足对比要求的文字；`setTextVisible(False)` 后，百分比继续由上方状态标签显示。进度填充与轨道保持 4.00:1，满足必要图形 3:1。

## WCAG 量化

`theme.contrast_ratio()` 按 WCAG 2.x 计算不透明 sRGB 相对亮度：`(L1 + 0.05) / (L2 + 0.05)`，范围 1:1 到 21:1。普通文字目标为 4.5:1，大号文字和必要图形目标为 3:1。ClearType 次像素抗锯齿和半透明合成会改变截图中的单个边缘像素，因此精确对比度用样式表/palette 的标称前景和背景计算；像素测试只验证字形是否存在以及背景窗口是否已从原生深色切换为品牌色。

| 场景 | 修复前 | 修复后 |
|---|---:|---:|
| 父级 QMessageBox/QInputDialog 主要文字 | `#243449/#1e1e1e` **1.32:1** | `#243449/#edf2f8` **11.22:1** |
| UpdateDialog 普通按钮 | `#ffffff/#ffffff` **1.00:1** | `#33465f/#ffffff` **9.62:1** |
| UpdateDialog 进度条文字 | `#ffffff/#e6edf6` **1.18:1** | 隐藏文字，使用状态标签 `#586b82/#f4f7fb` |
| UpdateDialog 主按钮禁用态 | `#e8eef7/#9bb6e5` **1.76:1** | `#ffffff/#5d7294` **4.88:1** |
| 通用按钮禁用态 | `#a0adbf/#f1f4f9` **2.06:1** | `#53657e/#eef2f7` **5.29:1** |
| 输入框禁用态 | `#95a3b6/#f0f3f8` **2.30:1** | `#53657e/#eef2f7` **5.29:1** |
| 侧栏图标禁用态 | `#55718f/#142a44` **2.87:1** | `#7d97b5/#142a44` **4.82:1** |
| 侧栏主按钮禁用态 | `#6f8ca9/#1b344f` **3.63:1** | `#93aecb/#1b344f` **5.55:1** |
| 页面副标题/辅助说明 | `#74849a/#f2f5fa` **3.49:1** | `#5f7189/#f2f5fa` **4.56:1** |
| 中性状态标签 | `#64748b/#f1f4f8` **4.31:1** | `#56687f/#f1f4f8` **5.17:1** |
| 管理端离线租约/表格占位 | `#7b899d`/白 **3.55:1**，`#9aa9bc`/白 **2.39:1** | `#5f7189/#ffffff` **4.99:1** |
| 在线状态圆点 | `#10b981/#e7f7ef` **2.29:1** | `#0b7a57/#e7f7ef` **4.81:1** |
| 管理端运行中指标色条 | `#10b981/#ffffff` **2.54:1** | `#047857/#ffffff` **5.48:1** |
| 进度填充/轨道（必要图形） | `#2f6fde/#e6edf6` **4.00:1** | 保持 **4.00:1**，超过 3:1 |

输入框禁用态的最小背景 `#e9eef5` 对比度为 5.10:1；品牌实际使用 `#eef2f7`，达到 5.29:1。选择态 `#17396b/#e8f2ff`、原生选择 `#ffffff/#2563eb`、提示 `#f2f7ff/#11243c`、普通错误 `#b42318/#fdeeee`、内联通知与内联错误均纳入 `theme.TEXT_CONTRAST_CONTRACTS` 的自动断言。

## 可重复测试

`test_theme.py` 中的 `ThemeAccessibilityTests` 由 GitHub Actions 的 `python test_team.py` 自动发现，共 6 项，并在 Windows 原生平台与 offscreen 各自单独运行过。覆盖：

1. 全部普通/禁用/错误/提示/选择/悬停/工具提示契约与图形 3:1 门槛；
2. 浅色宿主与深色宿主 palette 注入后，Active、Inactive、Disabled 品牌角色一致；
3. 运行期 palette 改变后，信号/guard 恢复；
4. UpdateDialog 在两种宿主下都有真实深色字形，普通按钮角色和进度显示状态正确；
5. 管理员登录输入框在深色宿主下仍有真实字形；
6. 两个 GUI 根窗口的父级 QMessageBox、QInputDialog、QMenu 以及禁用按钮角色。

命令：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python test_theme.py -v
# Windows 原生 QPA，仍只在进程内注入 palette，不修改系统设置
$env:QT_QPA_PLATFORM = "windows"
python test_theme.py -v
```

## 截图与像素证据

所有 JSON 中的 `platform`、`color_scheme` 和 application palette 都随图保存：

- [原生 Windows 深色注入：修复后更新提示](theme-evidence/after/dark-update.png)；[修复前](theme-evidence/before/dark-update.png)。普通按钮字形像素从 **0 增至 299**；进度文字由白字改为隐藏，状态标签给出百分比。
- [Windows 深色注入：管理员父级消息框修复后](theme-evidence/after-controls/admin-message.png)；[修复前](theme-evidence/before-controls/admin-message.png)。顶层背景从 `#1e1e1e` 变为 `#edf2f8`，文字保持 `#243449`。
- [Windows 深色注入：客户端父级消息框修复后](theme-evidence/after-controls/client-message.png)；[修复前](theme-evidence/before-controls/client-message.png)；对应 [客户端输入对话框](theme-evidence/after-controls/client-input.png) / [管理员输入对话框](theme-evidence/after-controls/admin-input.png) 均变为浅背景。
- [Windows 原生深色注入完整客户端](theme-evidence/after/dark-client.png) 与 [完整管理端](theme-evidence/after/dark-admin.png)；[Windows 原生浅色客户端](theme-evidence/after/light-client.png) 与 [浅色管理端](theme-evidence/after/light-admin.png)。
- [offscreen 深色注入客户端](theme-evidence/after-offscreen/dark-client.png) 与 [管理端](theme-evidence/after-offscreen/dark-admin.png)。offscreen 下更新按钮字形像素由 **0 增至 160**；原生为 **0 增至 299**，属于字体渲染/DPI 差异，不用于精确对比度计算。

测量原始值见 [原生修复前](theme-evidence/before/dark-measurements.json)、[原生修复后](theme-evidence/after/dark-measurements.json)、[原生控件修复前](theme-evidence/before-controls/controls.json)、[原生控件修复后](theme-evidence/after-controls/controls.json)、[offscreen 修复前](theme-evidence/before-offscreen/dark-measurements.json) 和 [offscreen 修复后](theme-evidence/after-offscreen/dark-measurements.json)。

## 原生复现边界

执行机上只读查询 `HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize` 得到 `AppsUseLightTheme=1`、`SystemUsesLightTheme=1`，Windows 原生 QStyleHints 报告 Light，palette 为 `Window=#f0f0f0, WindowText=#000000`。任务禁止修改用户系统主题/注册表；也试过 Qt 6.10 的进程参数 `QT_QPA_PLATFORM=windows:darkmode=2`，它没有改变该机 palette，因此不能把它当真实系统深色复现。

深色证据来自两层明确标注的隔离注入：Windows 原生 QPA 的 `QStyleHints.setColorScheme(Qt.ColorScheme.Dark)` 将普通 Qt 应用 palette 变为 `#1e1e1e/#ffffff/#2d2d2d`；offscreen 无平台主题，测试手动注入同一角色集。前者经过真实 Windows 控件、字体与 Fusion 绘制路径，后者的 `colorScheme=Unknown` 且不能自行发出系统 palette 变化。两者都不是“用户把 Windows 全局切到深色”的现场验证；这项现场验收仍是限制项，但根因前景/背景角色已由原生注入与样式计算同时复现并覆盖。
