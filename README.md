<div align="center">

# 汕大校园网工具

![Version](https://img.shields.io/badge/version-v1.4.8.4-blue)
![Python](https://img.shields.io/badge/python-3.12+-green)
![License](https://img.shields.io/badge/license-MIT-orange)
![Build](https://img.shields.io/github/actions/workflow/status/Tiosa205g/touda_wifi_float/build-release.yml?branch=main)

一款为汕头大学校园网设计的桌面悬浮球工具，集成校园网自动登录、WebVPN 访问、实时网速监控与分流浮卡、快捷链接及插件扩展等功能。

[功能特性](#功能特性) • [截图展示](#-截图展示) • [安装](#安装) • [配置](#配置) • [使用说明](#使用说明) • [插件系统](#插件系统) • [开发](#开发) • [常见问题](#-常见问题)

</div>

---

## 功能特性

### 🌐 校园网管理

- **自动登录与定时重连**：自动检测校园网在线状态，支持自定义检测间隔（10–3600 秒）与断线自动重连
- **剩余流量监控**：水球波浪实时呈现剩余流量百分比，支持登录页与 netms 页面双通道兜底查询；悬停浮卡底部与托盘菜单实时展示已用/剩余流量
- **多账号切换**：支持保存多个校园网账号，通过设置界面或悬浮球右键菜单一键切换
- **状态识别**：实时区分在线、流量紧张、无限流、未登录状态，并联动悬浮球与胶囊配色

### 📊 实时网速胶囊与流量浮卡

- **零依赖原生采集**：基于 Windows `iphlpapi` 64 位 `GetIfTable2` 接口每秒采集本机物理网卡速率，精确过滤虚拟/回环/TUN 网卡并防休眠假尖峰
- **皮肤联动网速胶囊**：紧贴悬浮球下方常驻显示本机实时下载/上传速率，材质自动跟随「琉璃水球」「奶蛙」「星环极光」与浅/深色主题切换；启用 WebVPN 全局代理插件时自动切换为双行（本机 + 代理）展示
- **悬停/点击详细浮卡**：悬停或点击悬浮球/网速胶囊弹出详细流量卡片，展示本机实时速率、本次会话累计、近 30 秒迷你波形图与当前校园网剩余流量，支持一键重置本次会话统计
- **WebVPN 代理流量分流**：开启「WebVPN 全局代理」插件后，浮卡自动增加代理分流专区与独立 30 秒波形，支持按需展开/收起「直连透传」明细（亦可在设置中配置默认展开）
- **四种灵活显示模式**：支持「胶囊与悬停浮卡」「仅网速胶囊」「仅悬停浮卡」「关闭」四档即时切换；「关闭」时完全停止后台采集线程以节省资源

### 🔐 WebVPN 功能

- **自动登录与免密访问**：自动登录汕大 WebVPN，免去每次打开数盾 OTP 扫码登录的繁琐步骤
- **一键登录链接**：生成带凭证的 WebVPN 免密跳转链接，支持直接在浏览器打开或复制到剪贴板
- **链接批量转换**：将剪贴板中的单个或多个校内链接一键转换为 WebVPN 访问地址
- **TWFID 会话管理**：自动保存、复用与一键清理 TWFID 会话，支持右键快速复制 TWFID
- **6 位动态口令与教程**：右键一键复制 6 位 TOTP 口令；设置页内置实时口令预览与数盾密钥获取图文指引
- **校园快捷链接**：预设常用校园站点（汕大官网、教务系统、mystu 等），支持分组管理、剪贴板导入/导出及按需选择直连或 WebVPN 打开

### 🎨 界面与交互特性

- **悬浮球与多皮肤**：内置「琉璃水球」「奶蛙」（静置倾听、悬停播放动图）「星环极光」三款皮肤，并支持将 PNG / JPG / WebP 放入 `config/skins/` 作为自定义图片皮肤
- **屏幕吸边与贴边隐藏**：支持拖拽靠近屏幕上/左/右/下边缘自动吸附；鼠标离开后平滑收缩为轻量状态条，悬停即展开
- **新用户 4 步设置引导**：首次启动检测到未配置主账号时自动打开交互式配置向导（校园网账号 → WebVPN 与代理扩展 → 外观与偏好 → 常用操作），完成后自动隐藏导航入口（可在「常规 → 新手引导」随时再次进入）
- **Fluent 设置界面与智能托盘菜单**：卡片化分组设置页（常规 / WiFi 账户 / WebVPN / 外观与皮肤 / 常用链接 / 插件），设置即改即生效；系统托盘菜单顶部实时展示账号、状态徽章、剩余流量进度条与本机/代理实时网速，并自动置顶避让任务栏
- **单实例与窗口管理**：桌面置顶、多显示器跨屏顺滑移动与坐标恢复；重复启动程序时自动唤醒已有实例（含隐藏到托盘的悬浮球）
- **主题与启动管理**：在「外观与皮肤」中支持浅色/深色/自动主题实时切换；在「常规」中支持开机自启、静默启动到托盘、管理员启动
- **多源更新检查**：并发请求 GitHub Releases Atom、国内镜像与 jsDelivr CDN，兼顾国内直连与代理网络环境

### 🧩 插件扩展

- **动态插件系统**：基于 `pluggy` 的统一钩子规范，自动扫描并加载 `plugins/` 目录下的插件子目录，支持在设置页运行时启用/禁用与搜索过滤
- **深度集成能力**：插件可向悬浮球右键菜单注入自定义子菜单/动作、提供自定义设置界面或通用 `config.toml` 配置弹窗、向主程序推送实时流量统计（`get_traffic_stats`），以及向新手引导指定步骤内嵌扩展配置区块（`get_guide_section`）
- **丰富内置插件**：涵盖 WebVPN 全局代理、汕大 OA 通知查看与跨页历史搜索、汕大校园邮箱客户端、B站直播解析、静态 IP 切换与汕大服务号等实用功能

## 📸 截图展示

> 悬浮球（内置多款皮肤）

![悬浮球](/display/悬浮球.png)

> 网速胶囊（跟随皮肤材质与主题，支持本机单行 / 代理双行）

![网速胶囊](/display/网速胶囊.png)

> 实时流量浮卡（30 秒迷你波形、WebVPN 代理分流与直连透传明细）

![实时流量浮卡](/display/流量浮卡.png)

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
3. 首次运行会自动创建配置文件并弹出 4 步新用户设置引导

### 方式二：从源码运行

#### 环境要求

- Python 3.12 或更高版本
- Windows 操作系统
- [uv](https://docs.astral.sh/uv/) 包管理器（推荐）
- 可选：如需从源码使用 **WebVPN 全局代理** 插件，需安装 Go 以编译代理内核 `plugins/WebVPN代理/bin/webvpn_proxy.exe`（或直接从 Release 包中复制）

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

3. **（可选）编译 WebVPN 代理插件内核**

```powershell
powershell -ExecutionPolicy Bypass -File plugins\WebVPN代理\build.ps1
```

4. **运行程序**

```bash
uv run python main.py
```

## 配置

程序首次运行会在 `config` 目录下自动创建或补全配置文件（推荐通过软件内的「设置与引导」图形化修改，配置即改即生效）：

### 📁 配置文件结构

```
config/
├── main.toml          # 主配置（悬浮球位置/主题/皮肤/吸边/实时流量/定时器/WebVPN/启动/引导与插件禁用列表）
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
theme = "auto"                  # 主题: auto / light / dark
skin = "crystal"                # 悬浮球皮肤: crystal / naiwa / aurora / custom:<文件名>
edge_snap = true                # 靠近屏幕边缘自动吸附
edge_auto_hide = true           # 吸边后鼠标移开自动收缩为条状
traffic_display = "always"      # 实时网速显示: always(胶囊+浮卡) / capsule(仅胶囊) / hover(仅浮卡) / off(关闭)
traffic_show_direct = false     # 代理浮卡是否默认展开「直连透传」明细

[webvpn]
# 以下字段为可选项，便于程序自动登录 WebVPN；未填写时可在运行时登录
name = ""                       # WebVPN 用户名（学号，如 24sanzhang）
password = ""                   # WebVPN 密码（Base64 编码存储）
key = ""                        # 数盾 OTP 秘钥（用于生成 6 位口令）
twfid = ""                      # WebVPN TWFID（程序成功登录后会自动写入）

[startup]
run_as_admin = false            # 管理员启动（以管理员权限运行，仅打包版生效）
silent = false                  # 静默启动（启动后自动隐藏悬浮球到托盘）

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
password = ""                   # 校园网密码（Base64 编码）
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

推荐通过设置界面图形化配置（支持在「快速上手」引导向导第 2 步或「WebVPN」页面内实时验证 6 位动态口令并查看获取密钥教程；启用 WebVPN 全局代理插件时还可在引导第 2 步直接完成代理模式配置）：

1. 右键悬浮球或系统托盘 → **设置与引导** → **WebVPN** 选项卡（新用户首次启动可在引导向导第 2 步直接填写）
2. 填入用户名（学号，如 `24sanzhang`）、密码、数盾 OTP 密钥（可即时预览生成的 6 位口令核对无误）
3. 点击保存，配置自动写入文件并立即生效

如需手动编辑配置文件（`config/main.toml`），字段说明见上方。

> 小贴士：密码以 Base64 存储，仅为避免明文直观可读，并非强加密。

## 使用说明

### 基本操作

- **左键拖拽悬浮球**：移动位置（自动保存），靠近屏幕四边自动吸附，移开后收缩为轻量状态条，悬停即展开
- **左键双击悬浮球**：立即刷新校园网在线状态与剩余流量
- **悬停/点击悬浮球或网速胶囊**：查看实时流量详细浮卡（本机速率、30 秒波形、WebVPN 代理分流及校园网余量）；在「仅网速胶囊」模式下仅常驻展示紧凑速率，不弹出浮卡并保留悬浮球原生提示
- **右键悬浮球或网速胶囊**：打开多级功能菜单（链接、webvpn相关、账号、插件、外观与吸边、立即更新状态、设置与引导、隐藏）
- **系统托盘图标**：左键显示/隐藏悬浮球；右键菜单顶部实时展示账号、在线状态、剩余流量进度条与本机/代理实时网速，支持显示/隐藏悬浮球、立即刷新状态、打开设置与引导、退出程序

### 功能菜单

#### 🔗 链接菜单

- **剪切板链接**：自动提取剪贴板文本中的网址（含无协议头的裸域名），弹窗选择直接打开或通过 WebVPN 打开
- **自定义分组链接**：按 `links.toml` 中的分组展示预设与自定义链接（汕大官网、教务系统、mystu 等），点击后可选择直连或 WebVPN 访问

#### 🌐 webvpn相关 菜单

- **一键登录链接**：生成 WebVPN 免密跳转链接，弹窗选择直接在浏览器打开或复制到剪贴板
- **转换剪贴板链接**：识别并批量将剪贴板文本中的所有校内链接转换为 WebVPN 格式
- **复制6位口令**：将当前 TOTP 6 位动态口令复制到剪贴板
- **复制twfid**：后台确保登录有效后，将当前会话 TWFID 复制到剪贴板

#### 📱 账号菜单

- 列出所有已配置的校园网账号（`account_*.toml`），标注当前激活账号，支持一键切换并重新登录

#### 🧩 插件菜单

- 展示 `plugins/` 下所有已启用插件提供的功能入口与多级子菜单
- 可在「设置与引导 → 插件」中随时启用/禁用插件或打开插件专属设置

#### 🎨 外观与吸边菜单

- **切换皮肤**：在「琉璃水球」「奶蛙」「星环极光」及自定义图片皮肤间实时切换
- **屏幕吸边 / 贴边自动隐藏**：快速开关边缘吸附与自动收起行为
- **实时流量显示**：在「胶囊与悬停浮卡」「仅网速胶囊」「仅悬停浮卡」「关闭」四种模式间一键切换

### 常用场景指南

#### 链接批量转换

1. 复制包含单个或多个校内链接的文本到剪贴板
2. 右键悬浮球 → **webvpn相关** → **转换剪贴板链接**
3. 剪贴板中的校内链接会自动替换为 WebVPN 访问格式（已是 WebVPN 格式的链接会自动跳过）

> 小贴士：适合批量转换校内资料或下载链接。

#### B站直播解析（内置插件）

1. 确保已配置并登录 WebVPN（已获取有效 TWFID），且「B站直播解析」插件处于启用状态
2. 复制 B站直播间链接到剪贴板
3. 右键悬浮球 → **插件** → **B站直播解析** → **解析B站直播**
4. 在弹出的直播流地址列表中选择一条播放地址，即可自动通过 WebVPN 在浏览器中打开播放

#### 实时网速与代理流量分流

1. 默认开启「胶囊与悬停浮卡」模式，悬浮球下方常驻显示紧凑网速胶囊，悬停或点击即可查看 30 秒波形与本次会话统计
2. 若希望桌面更简洁，可在右键 **外观与吸边 → 实时流量显示**（或设置页 **外观与皮肤 → 实时流量显示**）切换为「仅网速胶囊」「仅悬停浮卡」或「关闭」
3. 启用「WebVPN 全局代理」插件后，网速胶囊自动切换为双行（本机 + 代理），浮卡同步展示 WebVPN 代理转发速率/波形及可折叠的「直连透传」明细

## 插件系统

项目内置基于 `pluggy` 的插件系统，默认递归扫描并加载 `plugins/` 目录下的所有子目录，只要目录中包含 `main.py` 且定义了约定的 `Plugin` 类即可自动发现。

### 目录结构（示例）

```
plugins/
├── plugin_sdk.py          # 插件公共 SDK（供各插件复用）
├── MyPlugin/
│   └── main.py
└── 另一个插件/
    ├── main.py
    └── config.toml        # 可选：提供后设置页自动支持可视化配置编辑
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

    # 可选钩子：
    # - on_setting(): 点击插件设置按钮时触发
    # - on_disable(): 插件被禁用时释放资源
    # - on_exit(): 程序退出时清理资源
    # - get_traffic_stats() -> dict | None: 提供实时流量统计快照（后台采集线程调用，需线程安全）
    # - get_guide_section(context: dict) -> dict | None: 向新手引导指定步骤内嵌扩展配置区块
```

> 完整依赖列表见 `pyproject.toml`。新增带额外依赖的插件后，可执行 `uv run python scripts/gen_nuitka_plugin_deps.py` 验证打包依赖扫描结果。

### 可用 API（注入给插件的 `api` 对象）

- `api.wifi`: 已实例化的校园网对象，支持登录、获取状态与流量等
- `api.webvpn`: 已实例化的 WebVPN 对象，支持自动登录、链接转换与 TWFID 信号订阅等
- `api.cfg`: `CfgParse` 类（用于线程安全地读取/写入插件自有 TOML 配置）
- `api.VERSION`: 主程序版本号
- `api.CFG_DIR` / `api.MAIN_CFG` / `api.LINKS_CFG`: 配置目录与核心配置文件路径
- `api.logger`: 日志记录器
- `api.app`: `QApplication` 实例
- `api.parent`: 悬浮球主窗口对象

注意：插件应当做好异常处理，避免阻塞 UI 线程；可结合 `src.touda.run_bg` 或工作线程执行耗时网络/IO 任务。

### 内置插件

| 插件 | 说明 |
|------|------|
| `example` | 示例插件，展示插件开发的基本结构与 SDK 用法（发布打包时自动排除） |
| `WebVPN代理` | WebVPN 全局代理插件（基于 STU-WebVPN4All，支持 SOCKS5/HTTP 混合代理、TUN 模式、Clash 联动避让、实时流量分流统计与新手引导第 2 步内嵌配置，由 [@easyhard007](https://github.com/easyhard007) 贡献） |
| `OA查看` | 汕大 OA 公开通知浏览、跨页历史搜索、本地缓存、详情与附件下载、新通知定时提醒及随窗口自适应条数（支持直连/代理/WebVPN 三级回退） |
| `邮箱` | 汕大校园邮箱（`@stu.edu.cn`）应用内收发客户端，支持 HTML 正文渲染、附件保存、新邮件提醒与窗口自适应列表 |
| `bilibili` | B站直播间链接解析插件，从剪贴板解析直播流并通过 WebVPN 在浏览器播放 |
| `切换ip` | 静态网络地址切换插件，支持配置并一键切换多组 IP/网关/DNS 方案（需管理员权限） |
| `汕大服务号` | 集成汕大服务号常用校内服务入口 |

## 开发

### 项目结构

```
touda_wifi_float/
├── main.py                 # 程序入口（单实例互斥锁/IPC 唤醒、提权检查、主题与首次引导调度）
├── pyproject.toml          # 项目配置与依赖声明（uv）
├── CHANGELOG.md            # 版本更新日志
├── config/                 # 配置文件目录（运行时自动生成，已 gitignore）
├── display/                # README 展示截图资源
├── src/                    # 核心功能模块
│   ├── touda.py            # 校园网/WebVPN 核心逻辑（纯 Python RSA + TOTP + netms 兜底 + run_bg）
│   ├── config.py           # 配置文件处理（CfgParse 线程安全缓存与原子写入）
│   ├── traffic_monitor.py  # 原生 iphlpapi GetIfTable2 实时流量采集与插件流量聚合引擎
│   ├── plugin_manager.py   # 插件管理器（基于 pluggy，支持菜单/流量/引导扩展钩子）
│   ├── tray.py             # 系统托盘与自动置顶避让任务栏的托盘右键菜单
│   ├── update_checker.py   # 多源并发更新检查（GitHub Atom / 镜像 / jsDelivr）
│   ├── win_float_ball.py   # 悬浮球主窗口、吸边贴边、流量胶囊/浮卡联动与多级右键菜单
│   └── logging_config.py   # 日志配置（轮转写入 last.log）
├── ui/                     # 界面模块
│   ├── float_ball.py       # 悬浮球 UI
│   ├── components/         # UI 组件
│   │   ├── waterball.py           # 悬浮球皮肤渲染画布
│   │   ├── traffic_widget.py      # 迷你波形图、常驻网速胶囊与悬停详细流量浮卡
│   │   ├── profile.py             # 托盘菜单账号、剩余流量与实时速率状态卡片
│   │   ├── frameless_dialog.py    # 通用无边框弹窗与更新弹窗
│   │   ├── plugin_config_dialog.py# 插件通用 config.toml 可视化配置弹窗
│   │   └── settings_cards.py      # 设置页通用 Fluent 卡片与引导组件
│   ├── skins/              # 悬浮球皮肤模块（琉璃水球/奶蛙/星环极光/自定义图片）
│   └── windows/            # 窗口页面
│       ├── settings_window.py     # Fluent 设置主窗口（常规/WiFi 账户/WebVPN/外观与皮肤/常用链接/插件）
│       └── guide_interface.py     # 新用户 4 步交互式设置引导页（支持插件扩展区块）
├── plugins/                # 插件目录
│   ├── plugin_sdk.py       # 插件公共 SDK
│   ├── example/            # 示例插件
│   ├── bilibili/           # B站直播解析插件
│   ├── 汕大服务号/          # 汕大服务号插件
│   ├── 切换ip/             # 静态地址切换插件
│   ├── WebVPN代理/         # WebVPN 全局代理插件（含 Go 代理内核源码，由 @easyhard007 贡献）
│   ├── OA查看/             # OA 通知查看、搜索与提醒插件
│   └── 邮箱/               # 汕大邮箱收发与新邮件提醒插件
├── tests/                  # pytest 单元测试（核心逻辑、流量采集与离屏 Qt UI）
├── scripts/                # 构建辅助脚本（Nuitka 插件依赖扫描）
├── res/                    # 图标与皮肤动图资源
└── .github/workflows/      # CI/CD 工作流（语法检查 / pytest / Nuitka + Go 自动构建发布）
```

### 技术栈

| 类别 | 组件 |
|------|------|
| UI 框架 | PySide6 + [PyQt-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets) |
| 网络请求 | requests + lxml + beautifulsoup4 |
| OTP/加密 | pyotp + 纯 Python RSA PKCS#1 v1.5 |
| 实时流量采集 | Windows 原生 `iphlpapi` (`GetIfTable2`) |
| 配置文件 | tomlkit |
| 插件系统 | pluggy |
| 代理内核（插件） | Go（WebVPN 全局代理 SOCKS5 / TUN 引擎） |
| Windows API | pywin32 + ctypes |
| 测试框架 | pytest |
| 包管理 | [uv](https://docs.astral.sh/uv/) |
| 打包工具 | Nuitka（GitHub Actions 自动构建） |

### 常用开发命令

```bash
uv sync                                                           # 安装运行依赖
uv run python main.py                                             # 启动程序
uv run python -m compileall . -q -x '\.venv|__pycache__|output'   # 语法检查（与 CI 一致）
uv run pytest -q                                                  # 运行单元测试
```

### 编译为可执行文件（GitHub Actions）

推送 `v*` 格式的 tag 即可自动触发 `build-release.yml` 构建工作流，使用 Nuitka 编译主程序并编译 WebVPN 代理 Go 内核，打包为 Release 附件发布：

```bash
git tag v1.x.x
git push origin v1.x.x
```

构建流程说明：

- 触发方式：分支 push 执行语法检查与 `pytest` 单元测试；推送 `v*` tag（或手动 `workflow_dispatch`）执行完整编译打包
- 依赖探测：构建前运行 `scripts/gen_nuitka_plugin_deps.py`，自动扫描 `plugins/` 下插件的 import，将插件运行时动态加载所需的模块以 `--include-package` / `--include-module` 显式打进 exe
- 产物：打包 `main.exe` + `res/` + `plugins/plugin_sdk.py` + 全部内置插件（含编译好的 `webvpn_proxy.exe`，不含 `example` 示例插件与 Go 源码）为压缩包发布

> 提示：插件通过 `importlib` 在运行时动态加载，Nuitka 静态分析无法覆盖，因此插件依赖必须由上述脚本显式声明，否则打包后运行会报 `No module named 'xxx'`。

## 🐛 常见问题

### Q: WebVPN 的 key 是什么？

1. 如果未激活 WebVPN，先到汕大服务号中激活；如果已激活，先解绑动态口令
2. 在 WebVPN 上登录注册，当需要数盾扫码时，切换"另一种格式"并复制，即为 key
3. 随后可以继续使用数盾扫码输入口令完成激活

> 也可以在软件内打开 **设置与引导 → WebVPN**（或新手引导第 2 步），查看内置的密钥获取教程并实时校验生成的 6 位口令。

### Q: 提示"登录失败，密码错误"

A: 请打开 **设置与引导 → WiFi 账户** 检查校园网账号与密码是否填写正确（界面保存会自动处理编码）。如果手动修改 `config/account_0.toml`，需注意密码字段为 Base64 编码。

### Q: WebVPN 登录失败

A:

1. 打开 **设置与引导 → WebVPN**，核对学号、密码与数盾 OTP 密钥，并比对实时生成的 6 位动态口令是否与数盾一致
2. 确认已在 WebVPN 绑定数盾 OTP
3. 查看程序目录下的 `last.log` 日志文件确认详细错误信息
4. 若频繁尝试失败导致账号被锁，请稍后再试或先通过浏览器手动登录一次

### Q: 悬浮球不显示流量，或想调整网速胶囊 / 浮卡显示方式

A:

1. 校园网剩余流量不显示：确认已成功登录校园网、网络连接正常，可双击悬浮球手动刷新或检查「常规 → WiFi 状态检查间隔」
2. 调整实时网速胶囊与详细浮卡：右键悬浮球 **外观与吸边 → 实时流量显示**（或进入 **设置与引导 → 外观与皮肤**），可在「胶囊与悬停浮卡」「仅网速胶囊」「仅悬停浮卡」「关闭」间自由切换

### Q: 源码无法启动或 WebVPN 代理插件提示缺少内核

A:

1. 确认 Python 版本 >= 3.12，并执行 `uv sync` 重新同步全部依赖（`pluggy` 等均已包含在 `pyproject.toml` 中）
2. 检查是否有杀毒软件误报拦截
3. 若从源码运行并启用 `WebVPN代理` 插件，需先安装 Go 并执行 `plugins\WebVPN代理\build.ps1` 编译 `plugins/WebVPN代理/bin/webvpn_proxy.exe`，或直接下载预编译 Release 版本

## 🤝 贡献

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
