# WebVPN 全局代理插件

> 本插件来自于 GitHub 用户 [@easyhard007](https://github.com/easyhard007) 的贡献（基于 **STU-WebVPN4All**）。

将 **STU-WebVPN4All** 本地透明代理与 TUN 虚拟网卡引擎无缝集成到 **Touda WiFi** 中：

- **统一自动认证**：直接复用 Touda WiFi 已配置的 WebVPN 账号与 TOTP 动态口令自动登录并实时同步 `TWFID`；不再弹窗登录、不再重复查询校园网或开启多余托盘图标。
- **三种分流规则**：
  - `仅校内 + 学术`（默认）：校内系统（含内网 IP）与知网 / IEEE / Springer 等学术库走 WebVPN，其余按直连规则。
  - `全局模式`：除认证门户与绕过域名外全部走 WebVPN。
  - `直连模式`：全部走直连规则。
- **双接入形态**：
  - **本地 HTTP/HTTPS 代理 + Windows 系统代理**：免管理员权限即可使用，退出或禁用插件时自动还原系统代理。
  - **TUN 虚拟网卡模式**（Wintun + gVisor）：接管系统级 TCP/UDP/DNS 流量，支持自动避让 Clash TUN 并开启本地回环接力。
- **Clash Verge & 局域网共享**：内置 Clash 扩展脚本导出、动态 PAC 与手机共享代理（支持局域网下载根证书）。
- **每机独立根证书**：本地随机生成 ECDSA 根证书并支持一键安装/卸载到当前用户受信任根证书库。
