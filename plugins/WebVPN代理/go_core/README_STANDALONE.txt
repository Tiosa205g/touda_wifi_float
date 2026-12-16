STU WebVPN 独立代理内核使用说明
================================

1. 快速启动
-----------
方式 A：直接运行，在控制面板中填入 TWFID
  Windows:  webvpn_proxy.exe
  Linux/macOS:  ./webvpn_proxy

启动后打开终端打印的控制面板地址（默认 http://127.0.0.1:18119/），
在页面中粘贴浏览器登录学校 WebVPN 后获得的 TWFID（支持纯值或 TWFID=xxxx），
保存后代理立即生效（默认代理地址 http://127.0.0.1:18118，同时支持 HTTP/HTTPS 与 SOCKS5）。

方式 B：带 TWFID 参数或环境变量启动
  webvpn_proxy --twfid <你的TWFID>
  或设置环境变量 WEBVPN_TWFID=<你的TWFID> 后直接运行。

2. 常用命令行参数
-----------------
  --twfid <val>            初始 TWFID（纯值或 TWFID=xxxx）
  --port <port>            覆盖本地代理监听端口（默认 18118）
  --control-port <port>    覆盖控制面板端口（默认 18119）
  --mode <rule>            覆盖分流规则：direct | campus | all（默认 campus）
  --allow-lan              监听 0.0.0.0，允许局域网/远程访问代理与控制面板
  --panel-password <pwd>   指定独立模式控制面板远程访问密码（也支持环境变量 WEBVPN_PANEL_PASSWORD）
  --open                   启动后自动用默认浏览器打开控制面板
  --data-dir <dir>         覆盖配置与证书存放目录
  --keepalive <sec>        覆盖保活心跳间隔秒数（0 为关闭，默认 180）
  --tun                    仅 Windows amd64：启动时开启 TUN 虚拟网卡模式（需管理员权限）
  --version                打印版本号并退出
  --help                   查看完整参数说明

3. 远程访问与控制面板密码安全提示
---------------------------------
- 本机访问 http://127.0.0.1:18119/ 免密；
- 开启 --allow-lan 后，局域网/远程访问控制面板需输入密码（默认 123456）；
  /ca.crt 与 /proxy.pac 保持免密以便手机或浏览器配置。
- 开启局域网访问时，请务必通过 --panel-password、WEBVPN_PANEL_PASSWORD
  或在控制面板「高级设置」中修改默认密码 123456！

4. HTTPS 根证书信任（消除浏览器安全警告）
-----------------------------------------
- Windows：可在控制面板点击「一键安装到系统」。
- macOS：从控制面板下载 STU-WebVPN-RootCA.crt，导入「钥匙串访问」设为始终信任，或执行：
    sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain STU-WebVPN-RootCA.crt
- Linux：从控制面板下载 STU-WebVPN-RootCA.crt，按发行版安装到系统证书库：
    # Debian / Ubuntu
    sudo cp STU-WebVPN-RootCA.crt /usr/local/share/ca-certificates/stu-webvpn.crt && sudo update-ca-certificates
    # RHEL / Fedora / Arch
    sudo cp STU-WebVPN-RootCA.crt /etc/pki/ca-trust/source/anchors/ && sudo update-ca-trust
  （Firefox 等浏览器可能需要在浏览器证书设置中单独导入）

5. 平台差异说明
---------------
- Windows (amd64)：完整支持本地混合代理、系统代理、WinHTTP、一键安装根证书与 Wintun TUN 模式。
- Linux / macOS：支持本地 HTTP/HTTPS & SOCKS5 混合代理、Web 控制面板、PAC/Clash 脚本与 CA 下载；
  TUN、系统代理与一键装证书不支持，请在系统或应用中手动配置代理并信任 ca.crt。
