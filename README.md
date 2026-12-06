
<div align="center">

# 汕大校园网工具

![Version](https://img.shields.io/badge/version-v1.4.8.1-blue)
![Python](https://img.shields.io/badge/python-3.12+-green)
![License](https://img.shields.io/badge/license-MIT-orange)
![Build](https://img.shields.io/github/actions/workflow/status/Tiosa205g/touda_wifi_float/.github/workflows/build-release.yml?branch=main)

一款为汕头大学校园网设计的桌面悬浮球工具，集成校园网登录、WebVPN 访问、流量监控与插件扩展等功能。

[功能特性](#功能特性) • [安装](#安装) • [使用说明](#使用说明) • [配置](#配置) • [插件系统](#插件系统) • [开发](#开发) • [常见问题](#-常见问题)

</div>

---

## 功能特性

### 🌐 校园网管理

- **自动登录**：自动检测登录状态，支持定时自动重连（默认间隔可调）
- **流量监控**：水球波浪实时显示剩余流量百分比，悬停提示与托盘菜单实时展示已用/剩余流量
- **多账号切换**：支持保存多个账号，通过设置界面或悬浮球右键菜单一键切换
- **状态显示**：实时区分在线、无限流、未登录状态

### 🔐 WebVPN 功能

- **一键登录**：自动登录汕大 WebVPN，免去传统每次打开数盾 OTP 扫码登录
- **链接转换**：自动将普通校内链接转换为 WebVPN 访问地址
- **TWFID 管理**：自动保存、复用与一键清理 TWFID 会话，免重复认证
- **口令预览与指引**：设置页支持实时预览当前 6 位 TOTP 动态口令，并内置数盾密钥获取教程
- **快捷访问**：预设常用校园链接（教务系统、mystu 等），支持分组管理与剪贴板导入/导出

### 🎨 界面与交互特性

- **悬浮球与多皮肤**：内置「琉璃水球」「奶蛙」（静置倾听、悬停播放动图）「星环极光」三款皮肤，并支持将 PNG / JPG / WebP 放入 `config/skins/` 作为自定义图片皮肤
- **屏幕吸边与贴边隐藏**：支持拖拽靠近屏幕上/左/右/下边缘自动吸附；鼠标离开后平滑收缩为轻量状态条，悬停即展开
- **新用户设置引导**：首次启动检测到未配置主账号时自动打开 4 步交互式配置向导，完成后自动隐藏导航入口（可在「常规 → 新手引导」随时再次进入）
- **Fluent 设置界面与托盘菜单**：卡片化分组设置页，支持皮肤多状态实时模拟预览、链接分栏编辑、插件搜索过滤及设置即改即生效；系统托盘菜单顶部实时展示账号、状态徽章与剩余流量进度条
- **窗口置顶与多屏支持**：始终保持桌面置顶，支持多显示器跨屏顺滑移动与坐标自动恢复
- **主题与启动管理**：支持浅色/深色/自动主题，以及开机自启、静默启动、管理员启动
- **多源更新检查**：并发请求 GitHub Releases Atom、国内镜像与 jsDelivr CDN，兼顾国内直连与代理（梯子）网络环境

### 🔗 扩展功能

- **B站直播解析**：支持哔哩哔哩直播链接解析播放
- **自定义链接**：支持添加和管理自定义常用链接
- **剪贴板操作**：快速处理剪贴板中的链接

### 🧩 插件扩展

- **动态插件系统**：支持在 `plugins/` 目录中以子文件夹形式放置插件，运行时自动发现与加载
- **菜单集成**：插件可向悬浮球右键菜单注入自定义子菜单/动作
- **统一钩子接口**：基于 pluggy 的钩子规范，简洁可维护

## 📸 截图展示

> 悬浮球（内置多款皮肤）

![悬浮球](/display/悬浮球.png)

> 右键菜单 & 系统托盘菜单

![菜单](/display/右键菜单.png)
![托盘菜单](/display/托盘菜单.png)

> 新用户设置引导

![新手引导](/display/新手引导.png)

> 设置界面

![设置](/display/设置界面.png)

## 安装

### 方式一：下载预编译版本（推荐）

1. 从 [Releases](https://github.com/Tiosa205g/touda_wifi_float/releases) 下载最新版本的压缩包并解压到合适位置
2. 双击运行 `main.exe`
3. 首次运行会自动创建配置文件

### 方式二：从源码运行

#### 环境要求

- Python 3.12 或更高版本
- Windows 操作系统
- [uv](https://docs.astral.sh/uv/) 包管理器（推荐）

#### 安装步骤

1. **克隆仓库**

```bash
git clone https://github.com/Tiosa205g/touda_wifi_float.git
cd touda_wifi_float
```

2. **安装依赖**

```bash
uv sync
```

3. **运行程序**

```bash
uv run python main.py
```

提示：从源码运行若使用插件功能，请确保已安装 pluggy（已包含在项目依赖中，`uv sync` 会自动安装）。

## 配置

程序首次运行会在 `config` 目录下自动创建或补全配置文件：

### 📁 配置文件结构

```
config/
├── main.toml          # 主配置（悬浮球位置/主题/皮肤/吸边/定时器/WebVPN/启动/引导与插件禁用列表）
├── account_0.toml     # 校园网账号配置（可新增多个 account_N.toml）
├── links.toml         # 自定义链接配置（支持分组）
└── skins/             # 自定义悬浮球图片皮肤目录（PNG / JPG / WebP）
```

### 🔧 配置说明

#### `main.toml` - 主配置

```toml
[main]
current_account = "0"           # 当前使用的账号索引
x = 1351                        # 悬浮球 X 坐标
y = 138                         # 悬浮球 Y 坐标
timer_interval = 60000          # 自动检测间隔（毫秒）

[ui]
theme = "auto"                  # 主题: auto/light/dark
skin = "crystal"                # 悬浮球皮肤: crystal / naiwa / aurora / custom:<文件名>
edge_snap = true                # 靠近屏幕边缘自动吸附
edge_auto_hide = true           # 吸边后鼠标移开自动收缩为条状

[webvpn]
# 以下字段为可选项，便于程序自动登录 WebVPN；未填写时可在运行时登录
name = ""                       # WebVPN 用户名（学号，如 24sanzhang）
password = ""                   # WebVPN 密码（Base64 编码存储）
key = ""                        # 数盾 OTP 秘钥（用于生成 6 位口令）
twfid = ""                      # WebVPN TWFID（程序成功登录后会自动写入）

[startup]
run_as_admin = false            # 管理员启动（以管理员权限运行）
silent = false                  # 静默启动（启动后自动隐藏窗口到托盘）

[update]
auto_check = true               # 启动 3 秒后自动检查更新

[guide]
completed = false               # 新手引导是否已完成

[plugins]
disabled = []                   # 已禁用的插件目录名列表
```

#### `account_0.toml` - 账号配置

```toml
[setting]
name = ""                       # 校园网账号（如 24sanzhang）
password = ""                   # 校园网密码（Base64编码）
```

#### `links.toml` - 自定义链接

```toml
[汕大]
汕大官网 = "https://www.stu.edu.cn/"
教务系统 = "https://jw.stu.edu.cn/"
mystu = "https://my.stu.edu.cn/"

[常用]
# 添加你的自定义链接
```

### 🔑 配置 WebVPN

推荐通过设置界面图形化配置（支持在「快速上手」向导或「WebVPN」页面内实时验证 6 位动态口令并查看获取密钥教程）：

1. 右键悬浮球或系统托盘 → **设置与引导** → **WebVPN** 选项卡（新用户首次启动可在引导向导第 2 步直接填写）
2. 填入用户名（学号，如 `24sanzhang`）、密码、数盾 OTP 密钥（可即时预览生成的 6 位口令核对无误）
3. 点击保存，配置自动写入文件并立即生效

如需手动编辑配置文件（`config/main.toml`），字段说明见上方。

> 小贴士：密码以 Base64 存储，仅为避免明文直观可读，并非加密。

## 📖 使用说明

### 基本操作

- **左键拖拽悬浮球**：移动位置（自动保存），靠近屏幕边缘自动吸附，移开后收缩为状态条
- **左键双击悬浮球**：立即刷新校园网在线状态与剩余流量
- **右键悬浮球**：打开多级功能菜单（链接、WebVPN、账号、插件、外观与吸边、设置与引导、立即更新状态、隐藏）
- **系统托盘图标**：左键显示/隐藏悬浮球；右键菜单顶部实时显示在线状态与剩余流量进度条，支持隐藏/显示悬浮球、立即刷新状态、打开设置与引导、退出程序

### 功能菜单

#### 📱 账号菜单

- 切换已配置的校园网账号
- 支持多个账号快速切换

#### 🔗 链接菜单

- **剪切板链接**：打开并选择是否走 WebVPN 访问剪贴板中的链接
- **校园预设链接**：访问预设的校园常用链接（教务系统、mystu等），可选择是否通过 WebVPN
- 支持 B站直播链接解析

#### 🌐 WebVPN 菜单

- **复制一键登录链接**：生成 WebVPN 免密登录链接
- **转换剪贴板链接**：将剪贴板中的链接批量转换为 WebVPN 格式
- **复制6位口令**：复制当前的 OTP 动态口令
- **复制 TWFID**：复制用于登录的 TWFID

#### 🧩 插件菜单（如有插件）

- 加载 `plugins/` 下有效插件后，此菜单会展示插件提供的功能入口
- 每个插件可提供一个或多个动作/子菜单

#### 🎨 外观与吸边菜单

- **切换皮肤**：在「琉璃水球」「奶蛙」「星环极光」及自定义图片皮肤间实时切换
- **屏幕吸边 / 贴边自动隐藏**：快速开关边缘吸附与自动收起行为

### 高级功能

#### B站直播解析

1. 复制 B站直播间链接
2. 右键菜单 → 链接 → 剪切板链接
3. 选择"是"使用解析功能
4. 选择解析地址后自动播放（尽量选择特殊的）

#### 链接批量转换

1. 复制包含多个链接的文本到剪贴板
2. 右键菜单 → WebVPN → 转换剪贴板链接
3. 所有链接自动转换为 WebVPN 格式

> tips:可以用来批量解析下载链接

## 插件系统

项目内置基于 pluggy 的插件系统，默认扫描并加载 `plugins/` 目录下的所有子目录，只要该目录中包含 `main.py` 且定义了约定的 `Plugin` 类即可。

### 目录结构（示例）

```
plugins/
  MyPlugin/
    main.py
  另一个插件/
    main.py
```

### 最小可用插件模板

```python
# plugins/Example/main.py
import pluggy
from pathlib import Path

PLUGIN_NAME = '示例插件'
PLUGIN_VERSION = '1.0.0'
PLUGIN_PATH = Path(__file__).parent

# 使用与主程序一致的标识，不可修改
hook = pluggy.HookimplMarker("toudawifi")

class Plugin:  # 类名必须为 Plugin，不可修改
    @hook
    def start(self, api) -> bool:
        """插件加载时调用，返回 True 代表加载成功"""
        self.api = api
        # 可使用 api.wifi / api.webvpn 进行业务操作
        return True

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        return "一个最小可用的示例插件。"

    @hook
    def get_menu(self) -> list[dict]:
        # 在悬浮球菜单中添加一个动作
        return [{
            'function': '示例动作',
            'object': self.on_click
        }]

    def on_click(self):
        self.api.logger.info("示例动作被点击")

    # 可选钩子：on_setting / on_disable / on_exit
```

> 完整依赖列表见 `pyproject.toml`。

### 可用 API（注入给插件的 api 对象）

- `api.wifi`: 已实例化的校园网对象，支持登录、获取状态等
- `api.webvpn`: 已实例化的 WebVPN 对象，支持自动登录、链接转换等
- `api.cfg`: `CfgParse` 类（用于读取/写入插件自有配置）
- `api.VERSION`: 主程序版本号
- `api.CFG_DIR` / `api.MAIN_CFG` / `api.LINKS_CFG`: 配置目录与核心配置文件路径
- `api.logger`: 日志记录器
- `api.app`: QApplication 实例
- `api.parent`: 悬浮球主窗口对象

注意：插件应当做好异常处理，避免阻塞 UI 线程；可结合线程/异步在合适的线程中执行耗时任务。

### 内置插件

| 插件 | 说明 |
|------|------|
| `example` | 示例插件，展示插件开发的基本结构与 SDK 用法 |
| `bilibili` | B站直播间链接解析播放 |
| `汕大服务号` | 集成汕大服务号相关功能 |
| `切换ip` | 静态地址切换，支持配置多组网络地址 |
| `WebVPN代理` | WebVPN 全局代理插件（基于 STU-WebVPN4All 透明代理与 TUN 引擎，由 [@easyhard007](https://github.com/easyhard007) 贡献） |
| `OA查看` | 汕大 OA 公开通知浏览、详情查看、附件下载与新通知定时提醒（支持直连/代理/WebVPN 三级回退） |
| `邮箱` | 汕大校园邮箱（`@stu.edu.cn`）应用内收发客户端、HTML 正文与附件保存及新邮件提醒 |

## 开发

### 项目结构

```
touda_wifi_float/
├── main.py                 # 程序入口（单实例锁、主题与首次引导调度）
├── pyproject.toml          # 项目配置与依赖声明（uv）
├── config/                 # 配置文件目录（运行时自动生成）
├── src/                    # 核心功能模块
│   ├── touda.py            # 校园网/WebVPN 核心逻辑（纯 Python RSA + TOTP + run_bg）
│   ├── config.py           # 配置文件处理（CfgParse 线程安全缓存与原子写入）
│   ├── plugin_manager.py   # 插件管理器（基于 pluggy）
│   ├── tray.py             # 系统托盘与托盘右键菜单
│   ├── update_checker.py   # 多源并发更新检查（GitHub Atom / 镜像 / jsDelivr）
│   ├── win_float_ball.py   # 悬浮球主窗口、吸边贴边与多级右键菜单
│   └── logging_config.py   # 日志配置（轮转写入 last.log）
├── ui/                     # 界面模块
│   ├── float_ball.py       # 悬浮球 UI
│   ├── components/         # UI 组件
│   │   ├── waterball.py           # 悬浮球皮肤渲染画布
│   │   ├── profile.py             # 托盘菜单账号与流量状态卡片
│   │   ├── frameless_dialog.py    # 通用无边框弹窗与更新弹窗
│   │   ├── plugin_config_dialog.py# 插件通用 config.toml 可视化配置弹窗
│   │   └── settings_cards.py      # 设置页通用 Fluent 卡片与引导组件
│   ├── skins/              # 悬浮球皮肤模块（琉璃水球/奶蛙/星环极光/自定义图片）
│   └── windows/            # 窗口页面
│       ├── settings_window.py     # Fluent 设置主窗口（常规/账户/WebVPN/皮肤/链接/插件）
│       └── guide_interface.py     # 新用户 4 步交互式设置引导页
├── plugins/                # 插件目录
│   ├── example/            # 示例插件
│   ├── bilibili/           # B站直播解析插件
│   ├── 汕大服务号/          # 汕大服务号插件
│   ├── 切换ip/             # 静态地址切换插件
│   ├── WebVPN代理/         # WebVPN 全局代理插件（由 @easyhard007 贡献）
│   ├── OA查看/             # OA 通知查看与提醒插件
│   └── 邮箱/               # 汕大邮箱收发与新邮件提醒插件
├── tests/                  # pytest 单元测试（核心逻辑与离屏 Qt UI）
├── scripts/                # 构建辅助脚本（Nuitka 插件依赖扫描）
├── res/                    # 图标与皮肤动图资源
└── .github/workflows/      # CI/CD 工作流（语法检查 / pytest / Nuitka 自动构建）
```

### 技术栈

| 类别 | 组件 |
|------|------|
| UI 框架 | PySide6 + [PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets) |
| 网络请求 | requests + lxml + beautifulsoup4 |
| OTP/加密 | pyotp + 纯 Python RSA PKCS#1 v1.5 |
| 配置文件 | tomlkit |
| 插件系统 | pluggy |
| Windows API | pywin32 |
| 测试框架 | pytest |
| 包管理 | [uv](https://docs.astral.sh/uv/) |
| 打包工具 | Nuitka（GitHub Actions 自动构建） |

### 编译为可执行文件（GitHub Actions）

推送 `v*` 格式的 tag 即可自动触发 `build-release.yml` 构建工作流，使用 Nuitka 编译产物并作为 Release 附件发布：

```bash
git tag v1.x.x
git push origin v1.x.x
```

构建流程说明：

- 触发方式：推送 `v*` tag（或手动 `workflow_dispatch` 上传制品）
- 依赖探测：构建前运行 `scripts/gen_nuitka_plugin_deps.py`，自动扫描 `plugins/` 下插件的 import，将插件运行时动态加载所需的模块（含标准库子包如 `concurrent.futures`）以 `--include-package` / `--include-module` 显式打进 exe
- 产物：打包 `main.exe` + `res/` + 全部插件目录（不含 `example` 示例插件）为压缩包发布

> 提示：插件通过 `importlib` 在运行时动态加载，Nuitka 静态分析无法覆盖，因此插件依赖必须由上述脚本显式声明，否则打包后运行会报 `No module named 'xxx'`。

## 🐛 常见问题

### Q: WebVPN 的 key 是什么？

1. 如果未激活 WebVPN，先到汕大服务号中激活；如果已激活，先解绑动态口令
2. 在 WebVPN 上登录注册，当需要数盾扫码时，切换"另一种格式"并复制，即为 key
3. 随后可以继续使用数盾扫码输入口令完成激活

### Q: 提示"登录失败，密码错误"

A: 请检查 `account_0.toml` 中的账号密码是否正确，注意密码需要 Base64 编码。

### Q: WebVPN 登录失败

A:

1. 检查 `main.toml` 中 WebVPN 配置是否正确
2. 确认已绑定数盾 OTP，key 是否填写正确
3. 查看日志文件确认错误信息
4. 若频繁尝试失败导致账号被锁，请稍后再试或先通过浏览器手动登录一次

### Q: 悬浮球不显示流量

A:

1. 确认已成功登录校园网
2. 检查网络连接是否正常
3. 查看定时器间隔设置（`timer_interval`）

### Q: 源码无法启动

A:

1. 确认 Python 版本 >= 3.12
2. 重新安装依赖：`uv sync`
3. 检查是否有杀毒软件拦截
4. 若缺少 `pluggy` 导致插件系统报错，请手动安装：`uv add pluggy`


## 🤝贡献

欢迎提交 Issue 和 Pull Request！

1. Fork 本仓库
2. 创建你的特性分支 (`git checkout -b feature/AmazingFeature`)
3. 提交你的更改 (`git commit -m 'Add some AmazingFeature'`)
4. 推送到分支 (`git push origin feature/AmazingFeature`)
5. 打开一个 Pull Request

## 📄 许可证

本项目采用 MIT 许可证 - 查看 [LICENSE](LICENSE) 文件了解详情

## 👥 作者

- [@Tiosa205g](https://github.com/Tiosa205g)

## ⚠️ 免责声明

本工具仅供学习交流使用，请遵守学校网络使用规定。使用本工具产生的任何问题由使用者自行承担。

## 💖 致谢

- [@easyhard007](https://github.com/easyhard007) — 贡献 WebVPN 全局代理插件（STU-WebVPN4All）
- [PySide6](https://www.qt.io/qt-for-python)
- [PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets)
- [uv](https://docs.astral.sh/uv/)

---

<div align="center">

**如果这个项目对你有帮助，请给一个 ⭐️ Star！**

Made with ❤️ for STU

</div>
