# WebVPN 全局代理插件

> 本插件来自于 GitHub 用户 [@easyhard007](https://github.com/easyhard007) 的贡献（基于 **STU-WebVPN4All**）。

将 **STU-WebVPN4All** 本地透明代理与 TUN 虚拟网卡引擎无缝集成到 **Touda WiFi** 中：

- **统一自动认证**：直接复用 Touda WiFi 已配置的 WebVPN 账号与 TOTP 动态口令自动登录并实时同步 `TWFID`；不再弹窗登录、不再重复查询校园网或开启多余托盘图标。
- **两种分流核心与三种规则**：
  - `仅校内 + 学术`（默认）：校内系统（含内网 IP）与知网 / IEEE / Springer 等学术库走 WebVPN，其余按直连规则。
  - `全局模式`：除认证门户与绕过域名外 Web 请求走 WebVPN，非 HTTP/TLS、游戏 UDP、非校内网关超时/502 及 TLS 不兼容客户端在开启直连透传时自动回退直连。
  - `直连模式`：全部走直连规则。
- **双接入形态**：
  - **本地 HTTP / SOCKS5 混合代理 + Windows 系统代理**：同一端口同时承接 HTTP/HTTPS 与 SOCKS5（含 `UDP ASSOCIATE`），免管理员权限即可使用，退出或禁用插件时自动还原系统代理。
  - **TUN 虚拟网卡模式**（Wintun + gVisor）：接管系统级 TCP/UDP/DNS 流量；检测到 Clash TUN 时自动让路并启用本地混合接力（由 Clash SOCKS5 节点承载 TCP/UDP，游戏 UDP 经本插件直连物理网卡不堵塞）。
- **Clash Verge & 局域网共享**：内置 Clash 扩展脚本导出（自动生成 `STU-WebVPN` SOCKS5+UDP 节点与 `STU-WebVPN-Auto` 断连回落组）、动态 PAC 与手机共享代理（支持局域网下载根证书）。
- **每机独立根证书**：本地随机生成 ECDSA 根证书并支持一键安装/卸载到当前用户受信任根证书库。

## 独立运行（跨平台）

代理内核（`webvpn_proxy`）支持脱离 Touda WiFi 主程序在 Windows / Linux / macOS 上独立运行，GitHub Release 每个 `v*` 标签均会附带对应平台的独立压缩包（`webvpn-proxy-<tag>-<os>-<arch>.zip/.tar.gz`）：

```bash
# 方式 1：带 TWFID 参数直接运行（也支持环境变量 WEBVPN_TWFID）
./webvpn_proxy --twfid <你的TWFID>

# 方式 2：直接运行，在控制面板 (http://127.0.0.1:18119/) 中粘贴 TWFID
./webvpn_proxy --open

# 局域网 / 无头服务器部署（非本机访问控制面板需密码，默认 123456，建议显式修改）
./webvpn_proxy --allow-lan --panel-password <强密码>
```

> Linux / macOS 仅提供本地 HTTP/HTTPS & SOCKS5 混合代理与 Web 控制面板，不包含 TUN / 系统代理 / 一键装证书，请下载控制面板中的 `ca.crt` 后按提示手动信任。
