package control

const dashboardHTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>STU-webvpn4all</title>
<style>
  :root {
    --bg: #0b0f19;
    --card: #121826;
    --card-inner: #0d1320;
    --border: #233046;
    --border-hover: #3b4f70;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --primary: #3b82f6;
    --primary-hover: #2563eb;
    --primary-soft: rgba(59, 130, 246, 0.14);
    --ok: #22c55e;
    --ok-soft: rgba(34, 197, 94, 0.14);
    --warn: #f59e0b;
    --warn-soft: rgba(245, 158, 11, 0.15);
    --err: #ef4444;
    --err-soft: rgba(239, 68, 68, 0.15);
  }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body {
    margin: 0;
    background: radial-gradient(circle at top right, #131c31 0%, var(--bg) 48%);
    color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, "Microsoft YaHei", sans-serif;
    line-height: 1.5;
    min-height: 100vh;
  }
  a { color: #60a5fa; }
  .wrap { max-width: 940px; margin: 24px auto 52px; padding: 0 16px; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 18px;
  }
  .brand h1 { margin: 0; font-size: 22px; font-weight: 700; letter-spacing: 0.2px; color: #f8fafc; }
  .header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .lang-btn {
    padding: 5px 11px; border-radius: 999px; font-size: 12px; font-weight: 700;
    background: #1a2335; color: #e2e8f0; border: 1px solid #334155; cursor: pointer;
    transition: all .15s ease;
  }
  .lang-btn:hover { background: #263550; border-color: #60a5fa; color: #fff; }

  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
    border: 1px solid transparent;
  }
  .pill.ok { background: var(--ok-soft); color: #4ade80; border-color: rgba(34, 197, 94, 0.28); }
  .pill.warn { background: var(--warn-soft); color: #fbbf24; border-color: rgba(245, 158, 11, 0.3); }
  .pill.err { background: var(--err-soft); color: #f87171; border-color: rgba(239, 68, 68, 0.3); }
  .pill.info { background: var(--primary-soft); color: #60a5fa; border-color: rgba(59, 130, 246, 0.3); }

  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 14px;
    padding: 18px 20px; margin-bottom: 16px;
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.28);
    transition: border-color .2s ease, box-shadow .2s ease;
  }
  .card.highlight {
    border-color: var(--warn);
    box-shadow: 0 0 0 2px rgba(245, 158, 11, 0.25), 0 8px 24px rgba(0, 0, 0, 0.35);
  }
  .card h2 {
    margin: 0 0 12px; font-size: 15px; font-weight: 700; color: #f8fafc;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }

  .notice-banner {
    display: none;
    padding: 14px 16px; border-radius: 12px; margin-bottom: 16px; font-size: 13px;
    background: rgba(245, 158, 11, 0.12); color: #fde68a;
    border: 1px solid rgba(245, 158, 11, 0.38);
  }
  .notice-banner.show { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  .notice-banner .ntitle { font-weight: 700; font-size: 14px; color: #fbbf24; margin-bottom: 2px; }
  .notice-banner.info-banner {
    background: rgba(59, 130, 246, 0.12); color: #bfdbfe; border-color: rgba(59, 130, 246, 0.35);
  }

  .winhttp-warn {
    margin-top: 8px; padding: 9px 12px; border-radius: 8px; font-size: 12px; line-height: 1.55;
    background: rgba(239, 68, 68, 0.11); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.38);
  }
  .winhttp-warn b { color: #f87171; }

  .mode-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  @media (max-width: 720px) { .mode-grid { grid-template-columns: 1fr; } }
  .proxy-hero {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding: 12px 16px; margin-bottom: 14px; border-radius: 10px;
    background: linear-gradient(135deg, rgba(59, 130, 246, 0.16), rgba(15, 23, 42, 0.85));
    border: 1px solid rgba(59, 130, 246, 0.38);
  }
  .proxy-hero-left { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px; }
  .proxy-hero-label { font-size: 13px; font-weight: 600; color: #93c5fd; }
  .proxy-hero-addr {
    font-family: "Cascadia Code", "JetBrains Mono", Consolas, ui-monospace, monospace;
    font-size: 21px; font-weight: 800; letter-spacing: 0.4px; color: #f8fafc;
    user-select: all;
  }
  .proxy-hero-sub { font-size: 12px; color: var(--muted); }
  .mode-btn {
    text-align: left; padding: 12px 14px; border-radius: 10px;
    border: 1.5px solid var(--border); background: var(--card-inner); cursor: pointer;
    transition: all .15s ease; color: var(--text);
  }
  .mode-btn:hover:not(:disabled) { border-color: var(--border-hover); background: #162033; }
  .mode-btn.active {
    border-color: var(--primary); background: var(--primary-soft);
    box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.18);
  }
  .mode-btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .mode-btn .title { font-weight: 700; font-size: 14px; color: #f8fafc; }
  .mode-btn .desc { font-size: 12px; color: var(--muted); margin-top: 4px; }

  .switch-list { display: grid; gap: 10px; }
  .switch-row {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 11px 14px; border-radius: 10px; background: var(--card-inner); border: 1px solid #1c2638;
  }
  .switch-row.col { flex-direction: column; align-items: stretch; gap: 6px; }
  .switch-row-top { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .switch-row .label { font-weight: 600; font-size: 14px; color: #f1f5f9; }
  .switch-row .sub { font-size: 12px; color: var(--muted); margin-top: 2px; }

  .toggle { position: relative; display: inline-block; width: 44px; height: 24px; flex: 0 0 auto; }
  .toggle input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute; cursor: pointer; inset: 0; background: #334155;
    border-radius: 24px; transition: .2s;
  }
  .slider:before {
    position: absolute; content: ""; height: 18px; width: 18px; left: 3px; bottom: 3px;
    background: #f8fafc; border-radius: 50%; transition: .2s; box-shadow: 0 1px 3px rgba(0,0,0,0.4);
  }
  input:checked + .slider { background: var(--primary); }
  input:checked + .slider:before { transform: translateX(20px); }
  input:disabled + .slider { opacity: 0.4; cursor: not-allowed; }

  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
  @media (max-width: 720px) { .grid-2 { grid-template-columns: 1fr; } }

  .kv { display: grid; grid-template-columns: 118px 1fr; gap: 7px 10px; font-size: 13px; }
  .kv .k { color: var(--muted); }
  .kv .v { font-weight: 600; word-break: break-all; color: #e2e8f0; }
  code {
    background: #1e293b; color: #93c5fd; padding: 2px 6px; border-radius: 5px;
    border: 1px solid #2b3a52;
    font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px;
  }

  .progress-wrap {
    margin: 10px 0 4px; height: 8px; border-radius: 999px;
    background: #1e293b; overflow: hidden; display: none;
  }
  .progress-bar {
    height: 100%; width: 0%; border-radius: 999px;
    background: linear-gradient(90deg, #3b82f6, #60a5fa); transition: width .35s ease;
  }
  .progress-bar.warn { background: linear-gradient(90deg, #f59e0b, #fbbf24); }
  .progress-bar.danger { background: linear-gradient(90deg, #ef4444, #f87171); }

  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 13px; }
  button.btn, a.btn {
    display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600;
    border: 1px solid transparent; cursor: pointer; text-decoration: none;
    background: var(--primary); color: #fff; transition: background .15s, border-color .15s;
  }
  button.btn:hover:not(:disabled), a.btn:hover { background: var(--primary-hover); }
  button.btn.sec, a.btn.sec {
    background: #1a2335; color: #e2e8f0; border-color: #2d3c56;
  }
  button.btn.sec:hover:not(:disabled), a.btn.sec:hover { background: #233047; border-color: #3f5375; }
  button.btn.warn-btn {
    background: rgba(245, 158, 11, 0.18); color: #fbbf24; border-color: rgba(245, 158, 11, 0.45);
  }
  button.btn.warn-btn:hover:not(:disabled) { background: rgba(245, 158, 11, 0.28); }
  button.btn.danger {
    background: rgba(239, 68, 68, 0.12); color: #f87171; border-color: rgba(239, 68, 68, 0.35);
  }
  button.btn.danger:hover:not(:disabled) { background: rgba(239, 68, 68, 0.22); }
  button.btn:disabled { opacity: 0.48; cursor: not-allowed; }

  .lan-box {
    margin-top: 12px; padding: 13px 15px; border-radius: 10px;
    background: rgba(59, 130, 246, 0.1); border: 1px solid rgba(59, 130, 246, 0.32); font-size: 13px;
    color: #cbd5e1;
  }
  .lan-box h3 { margin: 0 0 6px; font-size: 13px; color: #60a5fa; }
  .lan-box ol { margin: 6px 0 0 18px; padding: 0; }
  .lan-box li { margin: 4px 0; }

  .input-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  input[type="text"], input[type="number"] {
    flex: 1; min-width: 180px; padding: 8px 11px; border-radius: 8px;
    border: 1px solid var(--border); background: var(--card-inner); color: var(--text);
    font-size: 13px; outline: none;
  }
  input[type="text"]:focus, input[type="number"]:focus { border-color: var(--primary); }
  input::placeholder { color: #64748b; }

  .toast {
    position: fixed; right: 20px; bottom: 20px; background: #1e293b; color: #f8fafc;
    border: 1px solid #334155; box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
    padding: 10px 16px; border-radius: 10px; font-size: 13px; opacity: 0;
    pointer-events: none; transition: opacity .2s; z-index: 99;
  }
  .toast.show { opacity: 1; }
  details { margin-top: 10px; }
  summary { cursor: pointer; font-size: 13px; color: var(--muted); user-select: none; }
  .muted-note { margin: 0 0 10px; font-size: 12.5px; color: var(--muted); }

  /* Live black terminal */
  .log-toolbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; margin-bottom: 10px;
  }
  .log-filters { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .chip {
    padding: 4px 10px; border-radius: 6px; font-size: 12px; font-weight: 600;
    border: 1px solid var(--border); background: var(--card-inner); color: var(--muted);
    cursor: pointer; transition: all .15s;
  }
  .chip:hover { border-color: var(--border-hover); color: var(--text); }
  .chip.active { background: var(--primary-soft); color: #60a5fa; border-color: rgba(59, 130, 246, 0.45); }
  .log-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; font-size: 12px; color: var(--muted); }
  .log-controls label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer; user-select: none; }
  .log-search {
    min-width: 150px !important; max-width: 210px; padding: 5px 9px !important; font-size: 12px !important;
  }
  .log-term {
    background: #04060b;
    border: 1px solid #1b2436;
    border-radius: 10px;
    padding: 10px 12px;
    height: 320px;
    min-height: 180px;
    resize: vertical;
    overflow-y: auto;
    font-family: "Cascadia Code", "JetBrains Mono", Consolas, ui-monospace, monospace;
    font-size: 12px;
    line-height: 1.55;
    color: #cbd5e1;
  }
  .log-term::-webkit-scrollbar { width: 8px; }
  .log-term::-webkit-scrollbar-track { background: #070a12; }
  .log-term::-webkit-scrollbar-thumb { background: #263248; border-radius: 4px; }
  .log-line { white-space: pre-wrap; word-break: break-all; padding: 1px 0; border-bottom: 1px solid rgba(30,41,59,0.28); }
  .log-time { color: #64748b; margin-right: 6px; }
  .log-tag {
    display: inline-block; min-width: 56px; text-align: center;
    padding: 0 5px; border-radius: 4px; font-size: 11px; font-weight: 700; margin-right: 7px;
  }
  .tag-WEBVPN { background: rgba(56, 189, 248, 0.16); color: #38bdf8; }
  .tag-WS     { background: rgba(167, 139, 250, 0.18); color: #c4b5fd; }
  .tag-DIRECT { background: rgba(148, 163, 184, 0.14); color: #94a3b8; }
  .tag-AUTH   { background: rgba(34, 197, 94, 0.16); color: #4ade80; }
  .tag-CAMPUS { background: rgba(16, 185, 129, 0.16); color: #34d399; }
  .tag-TUN    { background: rgba(99, 102, 241, 0.18); color: #a5b4fc; }
  .tag-BLOCK  { background: rgba(239, 68, 68, 0.18); color: #fca5a5; }
  .tag-SYS    { background: rgba(96, 165, 250, 0.14); color: #93c5fd; }
  .tun-meta {
    margin-top: 6px; padding: 8px 11px; border-radius: 8px; font-size: 12px; line-height: 1.55;
    background: rgba(59, 130, 246, 0.08); color: #cbd5e1; border: 1px solid rgba(59, 130, 246, 0.25);
  }
  .warn-inline { color: #fbbf24; }
  .lvl-warn .log-msg { color: #fbbf24; }
  .lvl-err  .log-msg { color: #f87171; }
  .lvl-ok   .log-msg { color: #e2e8f0; }
  .lvl-info .log-msg { color: #94a3b8; }
  .login-overlay {
    display: none; position: fixed; inset: 0; z-index: 999;
    background: rgba(11, 17, 32, 0.94); backdrop-filter: blur(8px);
    align-items: center; justify-content: center; padding: 20px;
  }
  .login-overlay.show { display: flex; }
  .login-card {
    width: 100%; max-width: 420px; background: #111827;
    border: 1px solid #1e293b; border-radius: 14px; padding: 24px;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.5);
  }
  .login-card h2 { margin: 0 0 8px; font-size: 18px; color: #f8fafc; }
  .login-err { color: #f87171; font-size: 12.5px; min-height: 18px; margin-top: 8px; }
  .login-links {
    margin-top: 16px; padding-top: 12px; border-top: 1px solid #1e293b;
    display: flex; gap: 10px; flex-wrap: wrap;
  }
  .ca-manual {
    margin-top: 10px; padding: 10px 12px; border-radius: 8px;
    background: rgba(59, 130, 246, 0.08); border: 1px solid rgba(59, 130, 246, 0.25);
    font-size: 12.5px; line-height: 1.65; color: #cbd5e1;
  }
  .ca-manual pre {
    margin: 6px 0 0; padding: 8px 10px; border-radius: 6px;
    background: #070a12; border: 1px solid #1e293b; overflow-x: auto;
    font-size: 11.5px; color: #93c5fd;
  }
</style>
</head>
<body>
<div id="loginOverlay" class="login-overlay">
  <div class="login-card">
    <h2 data-i18n="loginTitle">控制面板远程登录</h2>
    <p class="muted-note" data-i18n="loginDesc">当前通过局域网或远程访问独立代理控制面板，请输入面板密码（默认 123456）。</p>
    <form onsubmit="submitPanelLogin(event)">
      <div class="input-row">
        <input type="password" id="panelLoginPwd" autocomplete="current-password" data-i18n-placeholder="phPanelPwd" placeholder="输入面板密码">
        <button type="submit" class="btn" id="btnPanelLogin" data-i18n="btnPanelLogin">登录</button>
      </div>
      <div id="panelLoginErr" class="login-err"></div>
    </form>
    <div class="login-links">
      <a class="btn sec" href="/ca.crt" data-i18n="btnDownloadCAPlain">下载 ca.crt</a>
      <a class="btn sec" href="/proxy.pac" target="_blank" data-i18n="btnViewPAC">查看 PAC 脚本</a>
    </div>
  </div>
</div>

<div class="wrap" id="mainWrap">
  <header>
    <div class="brand">
      <h1 data-i18n="appTitle">STU WebVPN 代理控制面板</h1>
    </div>
    <div class="header-right">
      <div id="topStatus"><span class="pill info" data-i18n="loading">加载状态中...</span></div>
      <button id="btnLogout" class="lang-btn" style="display:none" onclick="logoutPanel()" data-i18n="btnLogout">退出登录</button>
      <button id="btnShutdown" class="lang-btn" style="display:none;border-color:#7f1d1d;color:#fca5a5" onclick="shutdownApp()" data-i18n="btnShutdown">退出程序</button>
      <button id="langToggle" class="lang-btn" onclick="toggleLang()">EN</button>
    </div>
  </header>

  <!-- Standalone default password warning -->
  <div id="defaultPwdNotice" class="notice-banner">
    <div>
      <div class="ntitle" data-i18n="defaultPwdTitle">安全提示：当前控制面板仍使用默认密码 123456</div>
      <div data-i18n="defaultPwdBody">已开启局域网访问，建议立即前往「高级设置」修改控制面板密码，或在启动时通过 --panel-password / WEBVPN_PANEL_PASSWORD 指定强密码。</div>
    </div>
    <button class="btn warn-btn" onclick="jumpToPwdSection()" data-i18n="defaultPwdBtn">去修改密码 ↓</button>
  </div>

  <!-- Standalone missing/expired TWFID notice -->
  <div id="twfidNotice" class="notice-banner">
    <div>
      <div class="ntitle" id="twfidNoticeTitle" data-i18n="twfidNoticeTitle">等待填入 TWFID</div>
      <div id="twfidNoticeBody" data-i18n="twfidNoticeBody">当前尚未配置有效的 WebVPN TWFID。请从浏览器登录学校 WebVPN 后复制 Cookie 中的 TWFID 填入下方，保存后代理将立即生效。</div>
    </div>
    <button class="btn warn-btn" onclick="jumpToAuthCard()" data-i18n="twfidNoticeBtn">前往填写 TWFID ↓</button>
  </div>

  <!-- First-use Root CA notice -->
  <div id="caNotice" class="notice-banner">
    <div>
      <div class="ntitle" data-i18n="caNoticeTitle">使用前必读：尚未安装本地 HTTPS 根证书</div>
      <div data-i18n="caNoticeBody">若要通过 WebVPN 正常访问 HTTPS 网站且浏览器不报安全警告，请先前往下方「本地 HTTPS 根证书」卡片完成安装（仅存本机、无需管理员权限、随时可卸载）。</div>
    </div>
    <button class="btn warn-btn" onclick="jumpToCACard()" data-i18n="caNoticeBtn">前往安装根证书 ↓</button>
  </div>

  <div id="remoteBanner" class="notice-banner info-banner">
    <div data-i18n="remoteBanner">当前通过局域网访问本页面：你可以直接下载根证书或复制代理配置给手机使用；修改电脑代理模式与系统设置请在本机浏览器或托盘中操作。</div>
  </div>

  <!-- 1. Routing Rules & Direct Passthrough -->
  <section class="card">
    <h2><span data-i18n="secMode">分流规则与直连策略</span> <span id="modeBadge" class="pill info">-</span></h2>
    <div class="proxy-hero">
      <div class="proxy-hero-left">
        <span class="proxy-hero-label" data-i18n="lblProxyAddr">本地代理地址</span>
        <span id="heroProxyAddr" class="proxy-hero-addr">127.0.0.1:18118</span>
        <span id="heroProxySub" class="proxy-hero-sub">HTTP / HTTPS / SOCKS5 (TCP + UDP)</span>
      </div>
      <button class="btn sec" style="padding:6px 12px;font-size:12.5px" onclick="copyProxyAddr()" data-i18n="btnCopyAddr">复制地址</button>
    </div>
    <div class="mode-grid">
      <button class="mode-btn" data-mode="direct" onclick="setMode('direct')">
        <div class="title" data-i18n="modeDirect">直连规则</div>
        <div class="desc" data-i18n="modeDirectDesc">全部流量按直连规则处理，暂不经过 WebVPN</div>
      </button>
      <button class="mode-btn" data-mode="campus" onclick="setMode('campus')">
        <div class="title" data-i18n="modeCampus">仅校内 + 学术</div>
        <div class="desc" data-i18n="modeCampusDesc">默认推荐：校内系统与学术库走 WebVPN，其余按直连规则</div>
      </button>
      <button class="mode-btn" data-mode="all" onclick="setMode('all')">
        <div class="title" data-i18n="modeAll">全局规则</div>
        <div class="desc" data-i18n="modeAllDesc">除网关与认证外所有 Web 站点走 WebVPN，非 Web 协议按直连规则</div>
      </button>
    </div>
    <div class="switch-list" style="margin-top:12px">
      <div class="switch-row">
        <div>
          <div class="label" data-i18n="lblDirectPass">直连规则：允许直连流量透传</div>
          <div class="sub" data-i18n="subDirectPass">开启时非 WebVPN 站点、游戏 UDP、SSH、非校内网关超时及 TLS 不兼容客户端自动经物理网卡直连透传；关闭时统一阻断，防止意外消耗校园网流量</div>
        </div>
        <label class="toggle">
          <input type="checkbox" id="chkDirectPass" onchange="saveSetting({direct_passthrough: this.checked})">
          <span class="slider"></span>
        </label>
      </div>
    </div>
  </section>

  <!-- 2. Work Modes (Proxy / TUN / System Proxy) & LAN Sharing & WinHTTP -->
  <section class="card">
    <h2 data-i18n="secAccess">工作模式与系统接入</h2>
    <div class="switch-list">
      <div class="switch-row">
        <div>
          <div class="label" data-i18n="lblProxyMode">代理模式（HTTP / SOCKS5 本地混合代理）</div>
          <div class="sub" id="proxyModeHint" data-i18n="subProxyMode">开启后在同一端口同时监听 HTTP/HTTPS 与 SOCKS5 (TCP+UDP)，供系统代理、局域网共享及 Clash 分流节点使用</div>
        </div>
        <label class="toggle">
          <input type="checkbox" id="chkProxyMode" onchange="toggleProxyMode(this.checked)">
          <span class="slider"></span>
        </label>
      </div>

      <div class="switch-row col" id="tunRow">
        <div class="switch-row-top">
          <div>
            <div class="label"><span data-i18n="lblTunMode">TUN 模式（虚拟网卡全系统接管）</span> <span id="tunAdminBadge" class="pill info" style="margin-left:6px">-</span></div>
            <div class="sub" data-i18n="subTunMode">使用 Wintun 虚拟网卡接管系统 TCP/UDP/DNS；支持 WebVPN 的协议走网关，其余按直连规则处理，并自动兼容 Clash TUN 及其他虚拟网卡</div>
          </div>
          <label class="toggle">
            <input type="checkbox" id="chkTunMode" onchange="toggleTunMode(this.checked)">
            <span class="slider"></span>
          </label>
        </div>
        <div class="tun-meta" id="tunMetaBox" style="display:none"></div>
      </div>

      <div class="switch-row" id="sysProxyRow">
        <div>
          <div class="label" data-i18n="lblSysProxy">设置代理为 Windows 系统代理</div>
          <div class="sub" id="sysProxyHint"></div>
        </div>
        <label class="toggle">
          <input type="checkbox" id="chkSysProxy" onchange="toggleSysProxy(this.checked)">
          <span class="slider"></span>
        </label>
      </div>

      <div class="switch-row col" id="winhttpRow">
        <div class="switch-row-top">
          <div>
            <div class="label" data-i18n="lblWinHTTP">WinHTTP 系统服务代理 + 本地计算机根证书（Windows 更新专用）</div>
            <div class="sub" data-i18n="subWinHTTP">一键执行 certutil 系统根证书安装与 netsh winhttp 代理配置（需一次管理员授权），让 Windows 更新等系统服务走 WebVPN</div>
          </div>
          <label class="toggle">
            <input type="checkbox" id="chkWinHTTP" onchange="toggleWinHTTP(this.checked)">
            <span class="slider"></span>
          </label>
        </div>
        <div class="winhttp-warn" id="winhttpWarnBox" data-i18n-html="winhttpWarn"></div>
      </div>

      <div class="switch-row">
        <div>
          <div class="label" data-i18n="lblAllowLAN">允许局域网连接（手机共享 WebVPN）</div>
          <div class="sub" data-i18n="subAllowLAN">开启后监听 0.0.0.0，同一 Wi-Fi 下的手机/平板可配置本机为 HTTP 代理走 STU WebVPN</div>
        </div>
        <label class="toggle">
          <input type="checkbox" id="chkAllowLAN" onchange="toggleAllowLAN(this.checked)">
          <span class="slider"></span>
        </label>
      </div>

      <div class="switch-row">
        <div>
          <div class="label" data-i18n="lblAcademic">校内模式包含学术资源</div>
          <div class="sub" data-i18n="subAcademic">开启后，在「仅校内+学术」模式下自动代理知网、IEEE、Springer、Nature 等学术数据库</div>
        </div>
        <label class="toggle">
          <input type="checkbox" id="chkAcademic" onchange="saveSetting({include_academic: this.checked})">
          <span class="slider"></span>
        </label>
      </div>
    </div>

    <div id="lanGuide" class="lan-box" style="display:none">
      <h3 data-i18n="lanGuideTitle">手机 / 局域网设备接入指南</h3>
      <div id="lanDetails"></div>
    </div>
  </section>

  <!-- 3. WebVPN Auth + Proxy Traffic -->
  <div class="grid-2">
    <section class="card" id="authCard">
      <h2><span data-i18n="secAuth">WebVPN 登录与保活</span> <span id="authBadge" class="pill info">-</span></h2>
      <p class="muted-note" id="authNote" data-i18n="authNote">已与主程序 Touda WiFi 联动：自动使用主程序账号与 TOTP 密钥登录并同步 TWFID。</p>
      <div class="kv">
        <div class="k" data-i18n="kTWFID">当前 TWFID</div><div class="v"><code id="twfidVal">-</code></div>
        <div class="k" data-i18n="kLastKeepalive">最近保活</div><div class="v" id="keepaliveInfo">-</div>
        <div class="k" data-i18n="kKeepaliveStats">保活统计</div><div class="v" id="keepaliveCounts">-</div>
        <div class="k" id="ssoRowKey" style="display:none" data-i18n="kSSOSync">SSO 同步</div><div class="v" id="ssoRowVal" style="display:none">-</div>
      </div>
      <div class="actions">
        <button class="btn" id="btnLogin" onclick="triggerLogin()" data-i18n="btnLogin">自动刷新 WebVPN 登录</button>
        <button class="btn sec" id="btnKeepalive" onclick="triggerKeepalive()" data-i18n="btnKeepalive">立即保活检测</button>
      </div>
      <details id="manualTwfidDetails">
        <summary id="manualTwfidSummary" data-i18n="sumManualTWFID">手动粘贴 TWFID（备用）</summary>
        <div class="input-row">
          <input type="text" id="twfidInput" data-i18n-placeholder="phTWFID" placeholder="粘贴 TWFID=xxxx 或纯 16 位十六进制值">
          <button class="btn sec" id="btnSaveTWFID" onclick="saveTWFID()" data-i18n="btnSave">保存</button>
        </div>
      </details>
    </section>

    <section class="card">
      <h2><span data-i18n="secTraffic">代理流量与请求统计</span> <span id="proxyStatsBadge" class="pill info">-</span></h2>
      <p class="muted-note" id="trafficNote" data-i18n="trafficNote">实时统计本地 WebVPN 代理转发流量与分流命中情况（校园网账号及余量由 Touda WiFi 悬浮球统一管理）。</p>
      <div class="kv">
        <div class="k" data-i18n="kProxyTraffic">本次代理流量</div><div class="v" id="proxyTraffic">↑ 0 B / ↓ 0 B</div>
        <div class="k" data-i18n="kReqStats">请求 / 监听</div><div class="v" id="reqStats">-</div>
      </div>
    </section>
  </div>

  <!-- 4. Local Root CA + Clash -->
  <div class="grid-2">
    <section class="card" id="caCard">
      <h2><span data-i18n="secCA">本地 HTTPS 根证书</span> <span id="caBadge" class="pill info">-</span></h2>
      <p class="muted-note" data-i18n="caNote">
        仅在本机随机生成 ECDSA 根证书，私钥绝不外泄。安装到当前用户受信任根证书库后，浏览器访问 HTTPS 站点经 WebVPN 转发将不再提示证书警告。
      </p>
      <div class="kv">
        <div class="k" data-i18n="kThumb">证书指纹</div><div class="v"><code id="caThumb">-</code></div>
      </div>
      <div class="actions">
        <button class="btn" id="btnInstallCA" onclick="certAction('install')" data-i18n="btnInstallCA">一键安装到系统</button>
        <button class="btn danger" id="btnUninstallCA" onclick="certAction('uninstall')" data-i18n="btnUninstallCA">卸载证书</button>
        <a class="btn sec" id="btnDownloadCA" href="/ca.crt" data-i18n="btnDownloadCA">下载 ca.crt（手机用）</a>
      </div>
      <div id="caManualGuide" class="ca-manual" style="display:none"></div>
    </section>

    <section class="card" id="clashCard">
      <h2 data-i18n="secClash">Clash 代理 / TUN 兼容与上游中转</h2>
      <p class="muted-note" data-i18n="clashNote">
        配合 Clash Verge 代理或 TUN 模式使用时，导出的扩展脚本将国内规则指向本地 SOCKS5 节点 STU-WebVPN（TCP/UDP 统一分流）；如需经 Clash 节点中转访问 WebVPN 网关，可开启下方开关并填写上游代理地址。
      </p>
      <div class="switch-list" style="margin-bottom:10px">
        <div class="switch-row">
          <div>
            <div class="label" data-i18n="lblUseUpstream">通过上游 Clash 代理访问 WebVPN 网关</div>
            <div class="sub" data-i18n="subUseUpstream">开启后，连接 webvpn.stu.edu.cn 将通过下方 HTTP 代理中转；关闭则由本机物理网卡直连网关</div>
          </div>
          <label class="toggle">
            <input type="checkbox" id="chkUseUpstream" onchange="saveSetting({use_upstream_proxy: this.checked})">
            <span class="slider"></span>
          </label>
        </div>
      </div>
      <div class="input-row">
        <input type="text" id="upstreamInput" data-i18n-placeholder="phUpstream" placeholder="如 http://127.0.0.1:7890（开启上方开关后生效）">
        <button class="btn sec" onclick="saveUpstream()" data-i18n="btnSave">保存</button>
      </div>
      <div class="actions">
        <a class="btn sec" href="/clash-script.js?download=1" data-i18n="btnDownloadClash">下载 Clash 扩展脚本</a>
        <a class="btn sec" href="/proxy.pac" target="_blank" data-i18n="btnViewPAC">查看 PAC 脚本</a>
      </div>
    </section>
  </div>

  <!-- 5. Advanced Settings -->
  <section class="card">
    <details id="advancedDetails">
      <summary style="font-weight:700;color:#e2e8f0" data-i18n="secAdvanced">高级设置与运行目录</summary>
      <div class="switch-list" style="margin-top:12px">
        <div class="switch-row" id="autoPopupRow">
          <div>
            <div class="label" data-i18n="lblAutoPopup">TWFID 失效时自动联动主程序重登</div>
            <div class="sub" data-i18n="subAutoPopup">检测到登录态过期时，自动调用 Touda WiFi 使用已保存账号与 TOTP 重新获取 TWFID</div>
          </div>
          <label class="toggle">
            <input type="checkbox" id="chkAutoPopup" onchange="saveSetting({auto_login_popup: this.checked})">
            <span class="slider"></span>
          </label>
        </div>
        <div class="switch-row">
          <div>
            <div class="label" data-i18n="lblKeepaliveSec">后台保活心跳间隔（秒，0 为关闭）</div>
            <div class="sub" data-i18n="subKeepaliveSec">建议保持 180 秒（3 分钟），防止会话闲置过期</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            <input type="number" id="keepaliveSec" min="0" max="3600" style="width:96px;min-width:96px">
            <button class="btn sec" onclick="saveKeepaliveSec()" data-i18n="btnSave">保存</button>
          </div>
        </div>
      </div>
      <div class="kv" style="margin-top:12px">
        <div class="k" data-i18n="kDataDir">数据与证书目录</div><div class="v"><code id="dataDir">-</code></div>
      </div>

      <div id="panelPwdSection" style="display:none;margin-top:14px;padding-top:12px;border-top:1px solid #1e293b">
        <div style="font-weight:600;font-size:13px;margin-bottom:4px" data-i18n="lblPanelPwdSec">控制面板远程访问密码（独立模式）</div>
        <p class="muted-note" id="panelPwdNote" data-i18n="panelPwdNote">仅局域网或远程访问本面板时需要验证密码（本机 127.0.0.1 免密）。默认密码为 123456，开启局域网共享时建议及时修改。</p>
        <div class="input-row" id="panelPwdForm">
          <input type="password" id="pwdCurInput" data-i18n-placeholder="phPwdCur" placeholder="当前密码（默认 123456）">
          <input type="password" id="pwdNewInput" data-i18n-placeholder="phPwdNew" placeholder="新密码（至少 4 位）">
          <input type="password" id="pwdConfirmInput" data-i18n-placeholder="phPwdConfirm" placeholder="确认新密码">
          <button class="btn sec" id="btnSavePwd" onclick="savePanelPassword()" data-i18n="btnSavePwd">修改密码</button>
        </div>
      </div>

      <div style="margin-top:14px;padding-top:12px;border-top:1px solid #1e293b">
        <div style="font-weight:600;font-size:13px;margin-bottom:4px" data-i18n="lblBypassList">永久直连绕过名单（逗号或空格分隔，仅将明确无需走 WebVPN 的域名放入）</div>
        <div class="input-row">
          <input type="text" id="bypassInput" data-i18n-placeholder="phBypass" placeholder="如 1.1.1.2, a.stu.edu.cn, geetest.com, fe3cr.delivery.mp.microsoft.com">
          <button class="btn sec" onclick="saveBypassDomains()" data-i18n="btnSaveBypass">保存绕过名单</button>
        </div>
        <div id="autoBypassBox" style="margin-top:10px;display:none">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
            <span style="font-size:12.5px;color:#fbbf24" data-i18n="lblAutoBypassList">当前已自动识别并切入直连透传的主机：</span>
            <button class="btn sec" style="padding:3px 9px;font-size:11.5px" onclick="clearAutoBypass()" data-i18n="btnClearAutoBypass">清空临时记录</button>
          </div>
          <div id="autoBypassList" style="display:flex;flex-wrap:wrap;gap:6px"></div>
        </div>
      </div>
    </details>
  </section>

  <!-- 6. Real-time Log Terminal -->
  <section class="card" id="logCard">
    <h2><span data-i18n="secLogs">实时流量与运行日志</span> <span id="logConnBadge" class="pill info">-</span></h2>
    <div id="tlsFailedBox" class="tun-meta" style="display:none;margin-bottom:10px;border-color:rgba(245,158,11,0.45);background:rgba(245,158,11,0.09)">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px">
        <span style="color:#fbbf24;font-weight:600" data-i18n="lblTLSFailedList">检测到不信任本地根证书 / TLS 握手中断的客户端域名（可一键加入永久直连）：</span>
        <button class="btn sec" style="padding:3px 9px;font-size:11.5px" onclick="clearAutoBypass()" data-i18n="btnClearTLSFailed">忽略并清空</button>
      </div>
      <div id="tlsFailedList" style="display:flex;flex-wrap:wrap;gap:6px"></div>
    </div>
    <div class="log-toolbar">
      <div class="log-filters">
        <button class="chip active" data-filter="all" onclick="setLogFilter('all')" data-i18n="fltAll">全部</button>
        <button class="chip" data-filter="webvpn" onclick="setLogFilter('webvpn')" data-i18n="fltWebVPN">仅 WebVPN</button>
        <button class="chip" data-filter="direct" onclick="setLogFilter('direct')" data-i18n="fltDirect">仅直连</button>
        <button class="chip" data-filter="block" onclick="setLogFilter('block')" data-i18n="fltBlock">已阻断</button>
        <button class="chip" data-filter="tun" onclick="setLogFilter('tun')" data-i18n="fltTun">TUN / 网卡</button>
        <button class="chip" data-filter="sys" onclick="setLogFilter('sys')" data-i18n="fltSys">系统 / 认证 / 错误</button>
        <input type="text" id="logSearch" class="log-search" data-i18n-placeholder="phLogSearch" placeholder="过滤域名或关键词..." oninput="rerenderLogs()">
      </div>
      <div class="log-controls">
        <label><input type="checkbox" id="chkAutoScroll" checked> <span data-i18n="lblAutoScroll">自动滚动</span></label>
        <label><input type="checkbox" id="chkPauseLog"> <span data-i18n="lblPauseLog">暂停</span></label>
        <button class="btn sec" style="padding:4px 10px;font-size:12px" onclick="clearLogs()" data-i18n="btnClear">清空</button>
      </div>
    </div>
    <div id="logTerm" class="log-term">
      <div class="log-line lvl-info"><span class="log-msg" id="logEmptyMsg">等待代理流量或系统事件...</span></div>
    </div>
  </section>
</div>

<div id="toast" class="toast"></div>

<script>
const I18N = {
  zh: {
    pageTitle: 'STU WebVPN 代理控制面板',
    appTitle: 'STU WebVPN 代理控制面板',
    langSwitch: 'EN',
    loading: '加载状态中...',
    caNoticeTitle: '使用前必读：尚未安装本地 HTTPS 根证书',
    caNoticeBody: '若要通过 WebVPN 正常访问 HTTPS 网站且浏览器不报安全警告，请先前往下方「本地 HTTPS 根证书」卡片完成安装（仅存本机、无需管理员权限、随时可卸载）。',
    caNoticeBtn: '前往安装根证书 ↓',
    remoteBanner: '当前通过局域网访问本页面：你可以直接下载根证书或复制代理配置给手机使用；修改电脑代理模式与系统设置请在本机浏览器或托盘中操作。',
    secMode: '分流规则与直连策略',
    lblProxyAddr: '本地代理地址',
    btnCopyAddr: '复制地址',
    toastCopied: '已复制代理地址：{addr}',
    modeDirect: '直连规则',
    modeDirectDesc: '全部流量按直连规则处理，暂不经过 WebVPN',
    modeCampus: '仅校内 + 学术',
    modeCampusDesc: '默认推荐：校内系统与学术库走 WebVPN，其余按直连规则',
    modeAll: '全局规则',
    modeAllDesc: '除网关与认证外所有 Web 站点走 WebVPN，非 Web 协议按直连规则',
    lblDirectPass: '直连规则：允许直连流量透传',
    subDirectPass: '开启时非 WebVPN 站点、游戏 UDP、SSH、非校内网关超时及 TLS 不兼容客户端自动经物理网卡直连透传；关闭时统一阻断，防止意外消耗校园网流量',
    secAccess: '工作模式与系统接入',
    lblProxyMode: '代理模式（HTTP / SOCKS5 本地混合代理）',
    subProxyMode: '开启后在同一端口同时监听 HTTP/HTTPS 与 SOCKS5 (TCP+UDP)，供系统代理、局域网共享及 Clash 分流节点使用',
    lblTunMode: 'TUN 模式（虚拟网卡全系统接管）',
    subTunMode: '使用 Wintun 虚拟网卡接管系统 TCP/UDP/DNS；支持 WebVPN 的协议走网关，其余按直连规则处理，并自动兼容 Clash TUN 及其他虚拟网卡',
    tunAdminOk: '管理员权限就绪',
    tunAdminNeed: '需提权（开启时自动弹窗授权）',
    tunMetaActive: '虚拟网卡运行中：{name} ({ip} / DNS {dns}) · 物理出口：{phys} · WebVPN TCP {tw} / 直连 TCP {td} / UDP {ud}',
    tunMetaStandby: '检测到 Clash TUN ({clash}) 运行中：本程序 TUN 已自动让路并保持 HTTP/SOCKS5 混合回环接力 (127.0.0.1:{port}) 供 Clash 分流；关闭 Clash TUN 后自动恢复 TUN 网卡',
    tunMetaClashDetected: '检测到 Clash TUN ({clash}) 运行中：当前未开启本程序代理或接力，建议开启「代理模式」或「TUN 模式」以配合 Clash 分流',
    tunMetaClashWarn: ' | 检测到 Clash TUN ({clash})：已自动开启兼容避让',
    tunMetaVirtWarn: ' | 识别到其他虚拟网卡（独立网段保留直连）：{virts}',
    lblTLSFailedList: '检测到客户端拒绝本地根证书或 TLS 中断（如 Electron/Node.js 客户端，可一键加直连白名单）：',
    btnClearTLSFailed: '忽略并清空',
    lblSysProxy: '设置代理为 Windows 系统代理',
    sysProxyNeedProxyHint: '请先开启上方「代理模式」，才可将本地代理设为 Windows 系统代理',
    sysProxyOccupiedHint: '检测到系统代理当前被其他软件占用（{ext}），已自动显示为关闭状态',
    sysProxyNormalHint: '开启后自动将 Windows 系统代理设为 127.0.0.1:{port}；若被其他软件占用将自动显示为关闭',
    lblWinHTTP: 'WinHTTP 系统服务代理 + 本地计算机根证书（Windows 更新专用）',
    subWinHTTP: '一键执行 certutil 系统根证书安装与 netsh winhttp 代理配置（需一次管理员授权），让 Windows 更新等系统服务走 WebVPN',
    winhttpWarn: '<b>⚠️ 重要提示：</b>开启 WinHTTP 会修改系统级服务代理，<b>若异常关闭或强杀进程，关闭 STU-webvpn4all 后可能导致部分 Windows 系统服务无法联网</b>！请务必通过右下角托盘「退出」正常关闭程序（优雅退出时将自动关闭并还原 WinHTTP），或更新完后在此手动关闭。',
    lblAllowLAN: '允许局域网连接（手机共享 WebVPN）',
    subAllowLAN: '开启后监听 0.0.0.0，同一 Wi-Fi 下的手机/平板可配置本机为 HTTP 代理走 STU WebVPN',
    lblAcademic: '校内模式包含学术资源',
    subAcademic: '开启后，在「仅校内+学术」规则下自动代理知网、IEEE、Springer、Nature 等学术数据库',
    lanGuideTitle: '手机 / 局域网设备接入指南',
    lanIPsLabel: '可用局域网 IP：',
    lanStep1: '手机连接与电脑相同的 Wi-Fi，在 Wi-Fi 代理中选择 <b>手动</b>：服务器 <code>{ip}</code>，端口 <code>{port}</code>（或使用自动 PAC：<code>{pac}</code>）。',
    lanStep2: '手机浏览器访问 <a href="{ca}"><code>{ca}</code></a> 下载并安装根证书（iOS 需在“设置 → 通用 → 关于本机 → 证书信任设置”中开启完全信任；Android 在安全设置中安装为 CA 证书）。',
    lanStep3: '如手机无法连接，请放行 Windows 防火墙对本程序的专用网络访问。',
    secAuth: 'WebVPN 登录与保活',
    authNote: '已与主程序 Touda WiFi 联动：自动使用主程序账号与 TOTP 密钥登录并同步 TWFID。',
    kTWFID: '当前 TWFID',
    kLastKeepalive: '最近保活',
    kKeepaliveStats: '保活统计',
    kSSOSync: 'SSO 登录态同步',
    ssoSyncedFmt: '{user} · 已注入 {n} 次',
    ssoPausedFmt: '登出保护暂停 ({sec}s)',
    ssoIdle: '等待同步',
    btnLogin: '自动刷新 WebVPN 登录',
    btnKeepalive: '立即保活检测',
    sumManualTWFID: '手动粘贴 TWFID（备用）',
    phTWFID: '粘贴 TWFID=xxxx 或纯 16 位十六进制值',
    btnSave: '保存',
    secTraffic: '代理流量与请求统计',
    trafficNote: '实时统计本地 WebVPN 代理转发流量与分流命中情况（校园网账号及余量由 Touda WiFi 悬浮球统一管理）。',
    kProxyTraffic: '本次代理流量',
    kReqStats: '请求 / 监听',
    proxyStatsActive: '运行中',
    proxyStatsIdle: '未监听',
    secCA: '本地 HTTPS 根证书',
    caNote: '仅在本机随机生成 ECDSA 根证书，私钥绝不外泄。安装到当前用户受信任根证书库后，浏览器访问 HTTPS 站点经 WebVPN 转发将不再提示证书警告。',
    kThumb: '证书指纹',
    btnInstallCA: '一键安装到系统',
    btnUninstallCA: '卸载证书',
    btnDownloadCA: '下载 ca.crt（手机用）',
    secClash: 'Clash 代理 / TUN 兼容与上游中转',
    clashNote: '配合 Clash Verge 代理或 TUN 模式使用时，导出的扩展脚本将国内规则指向本地 SOCKS5 节点 STU-WebVPN（TCP/UDP 统一分流）；如需经 Clash 节点中转访问 WebVPN 网关，可开启下方开关并填写上游代理地址。',
    lblUseUpstream: '通过上游 Clash 代理访问 WebVPN 网关',
    subUseUpstream: '开启后，连接 webvpn.stu.edu.cn 将通过下方 HTTP 代理中转；关闭则由本机物理网卡直连网关',
    phUpstream: '如 http://127.0.0.1:7890（开启上方开关后生效）',
    btnDownloadClash: '下载 Clash 扩展脚本',
    btnViewPAC: '查看 PAC 脚本',
    secAdvanced: '高级设置与运行目录',
    lblAutoPopup: 'TWFID 失效时自动联动主程序重登',
    subAutoPopup: '检测到登录态过期时，自动调用 Touda WiFi 使用已保存账号与 TOTP 重新获取 TWFID',
    lblKeepaliveSec: '后台保活心跳间隔（秒，0 为关闭）',
    subKeepaliveSec: '建议保持 180 秒（3 分钟），防止会话闲置过期',
    kDataDir: '数据与证书目录',
    kPinTray: '托盘图标固定',
    pinTrayDesc: 'Windows 默认会折叠新托盘图标到右下角 <code>^</code> 内，可直接把蓝色 S 图标拖到任务栏，或点此前往设置：',
    btnTaskbar: '打开任务栏托盘设置',
    lblBypassList: '永久直连绕过名单（逗号或空格分隔，仅将明确无需走 WebVPN 的域名放入）',
    phBypass: '如 1.1.1.2, a.stu.edu.cn, geetest.com, fe3cr.delivery.mp.microsoft.com',
    btnSaveBypass: '保存绕过名单',
    lblAutoBypassList: '当前已自动识别并切入直连透传的主机：',
    btnClearAutoBypass: '清空临时记录',
    btnPinBypass: '+永久直连',
    secLogs: '实时流量与运行日志',
    fltAll: '全部',
    fltWebVPN: '仅 WebVPN',
    fltDirect: '仅直连',
    fltBlock: '已阻断',
    fltTun: 'TUN / 网卡',
    fltSys: '系统 / 认证 / 错误',
    phLogSearch: '过滤域名或关键词...',
    lblAutoScroll: '自动滚动',
    lblPauseLog: '暂停',
    btnClear: '清空',
    logEmpty: '暂无匹配日志，访问网页后将在此实时滚动显示流量...',
    logLive: '实时推送中',
    logReconn: '重连中...',
    logUnavail: '不可用',
    stWaitLogin: '等待 WebVPN 登录...',
    stNoLogin: '未登录 WebVPN',
    stExpired: 'TWFID 已过期',
    stRunning: '运行中 · {mode}',
    authLogging: '登录中',
    authExpired: '已过期',
    authUnset: '未配置',
    authValid: '有效',
    kaCounts: '成功 {ok} 次 / 失效 {fail} 次 / 自动登录 {auto} 次',
    campusLogging: '登录中',
    campusOnline: '在线',
    campusNeedLogin: '未登录',
    campusOffline: '未连接',
    campusQuerying: '正在查询...',
    updatedAt: '更新于 {t}',
    reqStatsFmt: 'WebVPN {p} · 直连 {d} · 阻断 {b} · WS {w} ({addr})',
    caInstalled: '系统已信任',
    caNotInstalled: '未安装',
    toastMode: '已切换分流规则：{mode}',
    toastProxyOn: '已开启代理模式',
    toastProxyOff: '已关闭代理模式（已自动关闭相关系统代理）',
    toastTunOn: '已开启 TUN 虚拟网卡模式',
    toastTunOff: '已关闭 TUN 虚拟网卡模式',
    toastTunElevating: '正在申请管理员权限重启以开启 TUN 模式，请稍候...',
    toastSysOn: '已开启 Windows 系统代理',
    toastSysOff: '已关闭并恢复 Windows 系统代理',
    toastWinHTTPOn: '已安装系统根证书并开启 WinHTTP 代理（退出程序将自动还原）',
    toastWinHTTPOff: '已关闭并还原 WinHTTP 代理',
    toastLANOn: '已允许局域网连接 (0.0.0.0)',
    toastLANOff: '已切换为仅本机访问 (127.0.0.1)',
    toastSaved: '设置已保存',
    toastBadSec: '请输入有效秒数',
    toastPasteTWFID: '请先粘贴 TWFID',
    toastTWFIDSaved: 'TWFID 已保存并触发校验',
    toastLoginStarted: '已通知主程序 Touda WiFi 刷新 WebVPN 登录态',
    toastLoginRunning: '主程序正在刷新 WebVPN 登录态，请稍候',
    toastKAOk: '保活成功：TWFID 有效',
    toastKAFail: '保活未通过：请点击自动刷新 WebVPN 登录或检查主程序设置',
    toastCAInstalled: '本地根证书已安装到受信任根证书库',
    toastCAUninstalled: '本地根证书已卸载',
    toastTaskbar: '已打开 Windows 任务栏设置，请在“其他系统托盘图标”中开启 STU-webvpn4all',
    toastPinBypass: '已将 {host} 加入永久直连绕过名单',
    toastClearAutoBypass: '已清空临时自动直连记录',
    loginTitle: '控制面板远程登录',
    loginDesc: '当前通过局域网或远程访问独立代理控制面板，请输入面板密码（默认 123456）。',
    phPanelPwd: '输入面板密码',
    btnPanelLogin: '登录',
    btnLogout: '退出登录',
    btnShutdown: '退出程序',
    defaultPwdTitle: '安全提示：当前控制面板仍使用默认密码 123456',
    defaultPwdBody: '已开启局域网访问，建议立即前往「高级设置」修改控制面板密码，或在启动时通过 --panel-password / WEBVPN_PANEL_PASSWORD 指定强密码。',
    defaultPwdBtn: '去修改密码 ↓',
    twfidNoticeTitle: '等待填入 TWFID',
    twfidNoticeBody: '当前尚未配置有效的 WebVPN TWFID。请从浏览器登录学校 WebVPN 后复制 Cookie 中的 TWFID 填入下方，保存后代理将立即生效。',
    twfidNoticeExpiredTitle: 'TWFID 会话已过期',
    twfidNoticeExpiredBody: '请重新登录学校 WebVPN 获取新的 TWFID 并粘贴到下方保存。',
    twfidNoticeBtn: '前往填写 TWFID ↓',
    authNoteStandalone: '独立运行模式：请从浏览器登录学校 WebVPN 后复制 Cookie 中的 TWFID 粘贴到下方（也支持启动时通过 --twfid 或环境变量 WEBVPN_TWFID 传入）。',
    sumStandaloneTWFID: '填写 / 更新 TWFID',
    trafficNoteStandalone: '实时统计本地 WebVPN 代理转发流量与分流命中情况。',
    btnDownloadCAPlain: '下载 ca.crt',
    caManualBadge: '请手动信任',
    caManualDarwin: 'macOS 请先下载 <code>STU-WebVPN-RootCA.crt</code>，然后双击导入「钥匙串访问」设为始终信任，或在终端执行：<pre>sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain STU-WebVPN-RootCA.crt</pre>',
    caManualLinux: 'Linux 请先下载 <code>STU-WebVPN-RootCA.crt</code>，按发行版安装到系统证书库（Firefox 等浏览器可能需在证书设置中单独导入）：<pre># Debian / Ubuntu\nsudo cp STU-WebVPN-RootCA.crt /usr/local/share/ca-certificates/stu-webvpn.crt &amp;&amp; sudo update-ca-certificates\n# RHEL / Fedora / Arch\nsudo cp STU-WebVPN-RootCA.crt /etc/pki/ca-trust/source/anchors/ &amp;&amp; sudo update-ca-trust</pre>',
    lblPanelPwdSec: '控制面板远程访问密码（独立模式）',
    panelPwdNote: '仅局域网或远程访问本面板时需要验证密码（本机 127.0.0.1 免密）。默认密码为 123456，开启局域网共享时建议及时修改。',
    panelPwdOverridden: '当前密码由启动参数 --panel-password 或环境变量 WEBVPN_PANEL_PASSWORD 指定，如需修改请调整启动配置后重启。',
    phPwdCur: '当前密码（默认 123456）',
    phPwdNew: '新密码（至少 4 位）',
    phPwdConfirm: '确认新密码',
    btnSavePwd: '修改密码',
    toastPwdShort: '新密码长度至少为 4 位',
    toastPwdMismatch: '两次输入的新密码不一致',
    toastPwdSaved: '面板密码已更新',
    toastLoggedOut: '已退出登录',
    confirmShutdown: '确定要退出 WebVPN 代理程序吗？退出时会自动清理代理与 TUN 配置。',
    toastShuttingDown: '正在优雅退出程序...'
  },
  en: {
    pageTitle: 'STU WebVPN Control Panel',
    appTitle: 'STU WebVPN Control Panel',
    langSwitch: '中文',
    loading: 'Loading...',
    caNoticeTitle: 'First-Time Setup: Local HTTPS Root CA Not Installed',
    caNoticeBody: 'To proxy HTTPS websites through STU WebVPN without browser certificate warnings, please install the local Root CA in the "Local HTTPS Root CA" card below (generated per-machine, no admin needed, removable anytime).',
    caNoticeBtn: 'Go to Root CA ↓',
    remoteBanner: 'Viewing over LAN: you can download the Root CA or copy proxy settings for mobile devices. Please change routing rules or system settings from the host PC.',
    secMode: 'Routing Rules & Direct Policy',
    lblProxyAddr: 'Proxy Address',
    btnCopyAddr: 'Copy',
    toastCopied: 'Copied proxy address: {addr}',
    modeDirect: 'Direct Rule',
    modeDirectDesc: 'All traffic follows direct rule, bypassing WebVPN',
    modeCampus: 'Campus + Academic',
    modeCampusDesc: 'Recommended: STU campus & academic databases via WebVPN, others follow direct rule',
    modeAll: 'Global Rule',
    modeAllDesc: 'All web sites via WebVPN (except portals & auth); non-Web protocols follow direct rule',
    lblDirectPass: 'Direct Rule: Allow Direct Passthrough',
    subDirectPass: 'When ON, non-WebVPN domains, game UDP, SSH, timed-out non-campus gateway APIs, and TLS-incompatible clients auto-fallback via physical NIC; when OFF, block them to save campus quota',
    secAccess: 'Work Modes & System Access',
    lblProxyMode: 'Proxy Mode (Local HTTP / SOCKS5 Mixed Proxy)',
    subProxyMode: 'Listens on the local mixed HTTP/HTTPS + SOCKS5 (TCP & UDP) port for browsers, system proxy, LAN sharing, and Clash upstream node',
    lblTunMode: 'TUN Mode (Virtual NIC System-Wide Capture)',
    subTunMode: 'Captures TCP/UDP/DNS via Wintun; WebVPN-capable protocols go through WebVPN, others follow direct rule; compatible with Clash TUN & other virtual NICs',
    tunAdminOk: 'Admin Ready',
    tunAdminNeed: 'UAC Needed on Enable',
    tunMetaActive: 'TUN Active: {name} ({ip} / DNS {dns}) · Physical NIC: {phys} · WebVPN TCP {tw} / Direct TCP {td} / UDP {ud}',
    tunMetaStandby: 'Clash TUN ({clash}) detected: TUN yielded and auto-enabled mixed HTTP/SOCKS5 loopback bridge (127.0.0.1:{port}) for Clash routing; auto-resumes when Clash TUN stops',
    tunMetaClashDetected: 'Clash TUN ({clash}) detected: enable Proxy Mode or TUN Mode so Clash can route WebVPN traffic via 127.0.0.1:{port}',
    tunMetaClashWarn: ' | Clash TUN detected ({clash}): compatibility standby active',
    tunMetaVirtWarn: ' | Other virtual NICs preserved: {virts}',
    lblTLSFailedList: 'Hosts rejected by client TLS (e.g. Electron/Node.js apps ignoring system Root CA; click to bypass):',
    btnClearTLSFailed: 'Dismiss',
    lblSysProxy: 'Set as Windows System Proxy',
    sysProxyNeedProxyHint: 'Enable Proxy Mode above first before setting Windows System Proxy',
    sysProxyOccupiedHint: 'System proxy is currently occupied by another app ({ext}); automatically shown as OFF',
    sysProxyNormalHint: 'Sets Windows System Proxy to 127.0.0.1:{port}; auto-switches OFF if overwritten by another app',
    lblWinHTTP: 'WinHTTP Service Proxy + Machine Root CA (for Windows Update)',
    subWinHTTP: 'One-click elevated certutil LocalMachine Root install & netsh winhttp proxy setup so Windows Update routes via WebVPN',
    winhttpWarn: '<b>⚠️ Warning:</b> Enabling WinHTTP modifies the system-wide service proxy. <b>If STU-webvpn4all is force-killed or exits abnormally, Windows services may lose internet access after closing!</b> Always exit cleanly via the tray "Exit" menu (auto-resets WinHTTP) or toggle this off once updates finish.',
    lblAllowLAN: 'Allow LAN Connections (Mobile Sharing)',
    subAllowLAN: 'Binds to 0.0.0.0 so phones/tablets on the same Wi-Fi can route through STU WebVPN via this PC',
    lblAcademic: 'Include Academic Resources in Campus Rule',
    subAcademic: 'Proxies CNKI, IEEE, Springer, Nature, ScienceDirect, etc. in Campus + Academic rule',
    lanGuideTitle: 'Mobile / LAN Device Setup Guide',
    lanIPsLabel: 'Available LAN IPs: ',
    lanStep1: 'Connect your phone to the same Wi-Fi and set Wi-Fi Proxy to <b>Manual</b>: Host <code>{ip}</code>, Port <code>{port}</code> (or Auto PAC: <code>{pac}</code>).',
    lanStep2: 'Open <a href="{ca}"><code>{ca}</code></a> on your phone to download & install the Root CA (iOS: Settings → General → About → Certificate Trust Settings; Android: Install CA certificate in Security settings).',
    lanStep3: 'If the phone cannot connect, allow STU-webvpn4all through Windows Firewall on Private networks.',
    secAuth: 'WebVPN Auth & Keepalive',
    authNote: 'Synced with Touda WiFi: automatically logs in via saved account & TOTP and pushes TWFID.',
    kTWFID: 'Current TWFID',
    kLastKeepalive: 'Last Check',
    kKeepaliveStats: 'Statistics',
    kSSOSync: 'SSO Sync',
    ssoSyncedFmt: '{user} · {n} injects',
    ssoPausedFmt: 'Paused after logout ({sec}s)',
    ssoIdle: 'Waiting',
    btnLogin: 'Auto-Refresh WebVPN Login',
    btnKeepalive: 'Check Now',
    sumManualTWFID: 'Paste TWFID Manually (Fallback)',
    phTWFID: 'Paste TWFID=xxxx or 16-char hex value',
    btnSave: 'Save',
    secTraffic: 'Proxy Traffic & Statistics',
    trafficNote: 'Real-time local WebVPN proxy traffic & routing stats (campus account & quota are managed by Touda WiFi).',
    kProxyTraffic: 'Session Proxy Traffic',
    kReqStats: 'Requests / Bind',
    proxyStatsActive: 'Running',
    proxyStatsIdle: 'Idle',
    secCA: 'Local HTTPS Root CA',
    caNote: 'Random ECDSA Root CA generated locally on this machine; private key never leaves your PC. Installing it to CurrentUser Root eliminates HTTPS warnings.',
    kThumb: 'Thumbprint',
    btnInstallCA: 'Install to Windows',
    btnUninstallCA: 'Uninstall CA',
    btnDownloadCA: 'Download ca.crt (Mobile)',
    secClash: 'Clash Proxy / TUN Compatibility & Upstream',
    clashNote: 'When using Clash Verge (Proxy or TUN), the exported override routes domestic rules via the local SOCKS5 STU-WebVPN node (handling both TCP & UDP). Optionally enable upstream proxy below to relay WebVPN gateway connections via Clash.',
    lblUseUpstream: 'Relay WebVPN Gateway via Upstream Clash Proxy',
    subUseUpstream: 'When ON, dials webvpn.stu.edu.cn through the HTTP proxy below; when OFF, dials directly via physical NIC',
    phUpstream: 'e.g. http://127.0.0.1:7890 (active when toggle above is ON)',
    btnDownloadClash: 'Download Clash Script',
    btnViewPAC: 'View PAC Script',
    secAdvanced: 'Advanced Settings & Data Directory',
    lblAutoPopup: 'Auto-Relogin via Touda WiFi on TWFID Expiry',
    subAutoPopup: 'Automatically asks Touda WiFi to re-login with saved credentials & TOTP when session expires',
    lblKeepaliveSec: 'Keepalive Heartbeat Interval (sec, 0 = off)',
    subKeepaliveSec: '180 seconds (3 min) recommended to prevent idle session expiry',
    kDataDir: 'Data & CA Directory',
    kPinTray: 'Pin Tray Icon',
    pinTrayDesc: 'Windows hides new tray icons under the bottom-right <code>^</code> chevron by default. Drag the blue S icon to the taskbar or open settings: ',
    btnTaskbar: 'Open Taskbar Settings',
    lblBypassList: 'Permanent Direct Bypass Domains (comma or space separated)',
    phBypass: 'e.g. 1.1.1.2, a.stu.edu.cn, geetest.com, fe3cr.delivery.mp.microsoft.com',
    btnSaveBypass: 'Save Bypass List',
    lblAutoBypassList: 'Temporarily auto-bypassed hosts:',
    btnClearAutoBypass: 'Clear Temp List',
    btnPinBypass: '+Pin Direct',
    secLogs: 'Live Traffic & Runtime Logs',
    fltAll: 'All',
    fltWebVPN: 'WebVPN Only',
    fltDirect: 'Direct Only',
    fltBlock: 'Blocked',
    fltTun: 'TUN / NIC',
    fltSys: 'System / Auth / Errors',
    phLogSearch: 'Filter domain or keyword...',
    lblAutoScroll: 'Auto-scroll',
    lblPauseLog: 'Pause',
    btnClear: 'Clear',
    logEmpty: 'No matching logs yet. Browse any site to stream live traffic here...',
    logLive: 'Live',
    logReconn: 'Reconnecting...',
    logUnavail: 'Unavailable',
    stWaitLogin: 'Waiting for WebVPN login...',
    stNoLogin: 'WebVPN Not Logged In',
    stExpired: 'TWFID Expired',
    stRunning: 'Running · {mode}',
    authLogging: 'Logging In',
    authExpired: 'Expired',
    authUnset: 'Not Set',
    authValid: 'Valid',
    kaCounts: 'OK {ok} / Expired {fail} / Auto-Login {auto}',
    campusLogging: 'Logging In',
    campusOnline: 'Online',
    campusNeedLogin: 'Not Logged In',
    campusOffline: 'Unreachable',
    campusQuerying: 'Querying...',
    updatedAt: 'Updated {t}',
    reqStatsFmt: 'WebVPN {p} · Direct {d} · Blocked {b} · WS {w} ({addr})',
    caInstalled: 'Trusted',
    caNotInstalled: 'Not Installed',
    toastMode: 'Switched rule to: {mode}',
    toastProxyOn: 'Proxy Mode enabled',
    toastProxyOff: 'Proxy Mode disabled',
    toastTunOn: 'TUN Mode enabled',
    toastTunOff: 'TUN Mode disabled',
    toastTunElevating: 'Requesting Administrator permission to enable TUN Mode...',
    toastSysOn: 'Windows System Proxy enabled',
    toastSysOff: 'Windows System Proxy disabled and restored',
    toastWinHTTPOn: 'Machine Root CA installed & WinHTTP proxy enabled (auto-resets on clean exit)',
    toastWinHTTPOff: 'WinHTTP proxy disabled and reset',
    toastLANOn: 'LAN sharing enabled (0.0.0.0)',
    toastLANOff: 'Switched to loopback only (127.0.0.1)',
    toastSaved: 'Settings saved',
    toastBadSec: 'Please enter a valid number of seconds',
    toastPasteTWFID: 'Please paste a TWFID first',
    toastTWFIDSaved: 'TWFID saved and verification triggered',
    toastLoginStarted: 'Requested Touda WiFi to refresh WebVPN session',
    toastLoginRunning: 'WebVPN login refresh is already in progress',
    toastKAOk: 'Keepalive OK: TWFID is valid',
    toastKAFail: 'Keepalive failed: refresh WebVPN login or check Touda WiFi settings',
    toastCAInstalled: 'Local Root CA installed to CurrentUser Trusted Root store',
    toastCAUninstalled: 'Local Root CA uninstalled',
    toastTaskbar: 'Opened Windows Taskbar settings — toggle STU-webvpn4all under Other system tray icons',
    toastPinBypass: 'Added {host} to permanent direct bypass list',
    toastClearAutoBypass: 'Cleared temporary auto-bypass list',
    loginTitle: 'Control Panel Remote Login',
    loginDesc: 'Accessing standalone proxy control panel remotely. Enter panel password (default: 123456).',
    phPanelPwd: 'Enter panel password',
    btnPanelLogin: 'Login',
    btnLogout: 'Logout',
    btnShutdown: 'Exit App',
    defaultPwdTitle: 'Security Notice: Default Panel Password (123456) Active',
    defaultPwdBody: 'LAN access is enabled while using the default password. Please change it in Advanced Settings or pass --panel-password / WEBVPN_PANEL_PASSWORD.',
    defaultPwdBtn: 'Change Password ↓',
    twfidNoticeTitle: 'Waiting for TWFID',
    twfidNoticeBody: 'No valid WebVPN TWFID is configured yet. Log in to STU WebVPN in your browser, copy the TWFID cookie, and paste it below.',
    twfidNoticeExpiredTitle: 'TWFID Session Expired',
    twfidNoticeExpiredBody: 'Please log in to STU WebVPN again, copy the new TWFID cookie, and save it below.',
    twfidNoticeBtn: 'Enter TWFID ↓',
    authNoteStandalone: 'Standalone mode: copy the TWFID cookie after logging in to STU WebVPN and paste it below (or launch with --twfid / WEBVPN_TWFID).',
    sumStandaloneTWFID: 'Enter / Update TWFID',
    trafficNoteStandalone: 'Real-time local WebVPN proxy traffic and routing statistics.',
    btnDownloadCAPlain: 'Download ca.crt',
    caManualBadge: 'Manual Trust',
    caManualDarwin: 'On macOS, download <code>STU-WebVPN-RootCA.crt</code> and trust it in Keychain Access, or run:<pre>sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain STU-WebVPN-RootCA.crt</pre>',
    caManualLinux: 'On Linux, download <code>STU-WebVPN-RootCA.crt</code> and add it to the system trust store (Firefox may require importing in browser settings):<pre># Debian / Ubuntu\nsudo cp STU-WebVPN-RootCA.crt /usr/local/share/ca-certificates/stu-webvpn.crt &amp;&amp; sudo update-ca-certificates\n# RHEL / Fedora / Arch\nsudo cp STU-WebVPN-RootCA.crt /etc/pki/ca-trust/source/anchors/ &amp;&amp; sudo update-ca-trust</pre>',
    lblPanelPwdSec: 'Remote Panel Password (Standalone)',
    panelPwdNote: 'Required only for LAN/remote access (127.0.0.1 is passwordless). Default is 123456; change it when LAN access is enabled.',
    panelPwdOverridden: 'Password is set via --panel-password or WEBVPN_PANEL_PASSWORD. Update launch options and restart to change it.',
    phPwdCur: 'Current password (default 123456)',
    phPwdNew: 'New password (min 4 chars)',
    phPwdConfirm: 'Confirm new password',
    btnSavePwd: 'Update Password',
    toastPwdShort: 'New password must be at least 4 characters',
    toastPwdMismatch: 'New passwords do not match',
    toastPwdSaved: 'Panel password updated',
    toastLoggedOut: 'Logged out',
    confirmShutdown: 'Exit WebVPN proxy now? System proxy and TUN settings will be restored.',
    toastShuttingDown: 'Shutting down gracefully...'
  }
};

let currentLang = localStorage.getItem('stu_webvpn_lang') === 'en' ? 'en' : 'zh';
let lastStatus = null;
let logConnState = 'init';

function t(key, vars) {
  const dict = I18N[currentLang] || I18N.zh;
  let str = dict[key] !== undefined ? dict[key] : (I18N.zh[key] || key);
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      str = str.replaceAll('{' + k + '}', String(v));
    }
  }
  return str;
}

function modeName(m) {
  if (m === 'direct') return t('modeDirect');
  if (m === 'campus') return t('modeCampus');
  if (m === 'all' || m === 'clash') return t('modeAll');
  return m;
}

function applyStaticI18n() {
  document.documentElement.lang = currentLang === 'en' ? 'en' : 'zh-CN';
  document.title = t('pageTitle');
  document.getElementById('langToggle').textContent = t('langSwitch');
  document.querySelectorAll('[data-i18n]').forEach(el => {
    el.textContent = t(el.dataset.i18n);
  });
  document.querySelectorAll('[data-i18n-html]').forEach(el => {
    el.innerHTML = t(el.dataset.i18nHtml);
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
    el.placeholder = t(el.dataset.i18nPlaceholder);
  });
  updateLogBadge();
  if (lastStatus) renderStatus(lastStatus);
  if (logBuffer.length === 0) rerenderLogs();
}

function toggleLang() {
  currentLang = currentLang === 'zh' ? 'en' : 'zh';
  localStorage.setItem('stu_webvpn_lang', currentLang);
  applyStaticI18n();
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => el.classList.remove('show'), 3000);
}

function copyProxyAddr() {
  let addr = document.getElementById('heroProxyAddr').textContent.trim();
  if (lastStatus && !lastStatus.is_local_client && window.location.hostname) {
    addr = window.location.hostname + ':' + lastStatus.config.proxy_port;
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(addr).then(() => toast(t('toastCopied', { addr }))).catch(() => toast(addr));
  } else {
    toast(addr);
  }
}

function jumpToCACard() {
  const el = document.getElementById('caCard');
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  el.classList.add('highlight');
  setTimeout(() => el.classList.remove('highlight'), 2400);
}

function jumpToAuthCard() {
  const details = document.getElementById('manualTwfidDetails');
  if (details) details.open = true;
  const el = document.getElementById('authCard');
  if (el) {
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.classList.add('highlight');
    setTimeout(() => el.classList.remove('highlight'), 2400);
  }
  const inp = document.getElementById('twfidInput');
  if (inp) setTimeout(() => inp.focus(), 200);
}

function jumpToPwdSection() {
  const adv = document.getElementById('advancedDetails');
  if (adv) adv.open = true;
  const sec = document.getElementById('panelPwdSection');
  if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'center' });
  const inp = document.getElementById('pwdNewInput');
  if (inp && !inp.disabled) setTimeout(() => inp.focus(), 200);
}

let loginRequiredShown = false;
let standaloneTwfidAutoOpened = false;

function showLoginOverlay() {
  loginRequiredShown = true;
  lastStatus = null;
  stopLogStream();
  document.getElementById('loginOverlay').classList.add('show');
  const inp = document.getElementById('panelLoginPwd');
  if (inp && document.activeElement !== inp) {
    setTimeout(() => inp.focus(), 80);
  }
}

function hideLoginOverlay() {
  loginRequiredShown = false;
  document.getElementById('loginOverlay').classList.remove('show');
  document.getElementById('panelLoginErr').textContent = '';
}

async function submitPanelLogin(ev) {
  ev.preventDefault();
  const inp = document.getElementById('panelLoginPwd');
  const errEl = document.getElementById('panelLoginErr');
  const pwd = inp.value;
  errEl.textContent = '';
  try {
    await api('/panel/login', { password: pwd });
    inp.value = '';
    hideLoginOverlay();
    await refresh();
  } catch (e) {
    errEl.textContent = e.message || 'Login failed';
  }
}

async function logoutPanel() {
  try {
    await api('/panel/logout', {});
  } catch (e) {}
  toast(t('toastLoggedOut'));
  showLoginOverlay();
}

async function shutdownApp() {
  if (!confirm(t('confirmShutdown'))) return;
  try {
    await api('/shutdown', {});
    toast(t('toastShuttingDown'));
    stopLogStream();
  } catch (e) { toast(e.message); }
}

async function savePanelPassword() {
  const cur = document.getElementById('pwdCurInput').value;
  const np = document.getElementById('pwdNewInput').value.trim();
  const cf = document.getElementById('pwdConfirmInput').value.trim();
  if (np.length < 4) { toast(t('toastPwdShort')); return; }
  if (np !== cf) { toast(t('toastPwdMismatch')); return; }
  try {
    await api('/panel/password', { current_password: cur, new_password: np });
    document.getElementById('pwdCurInput').value = '';
    document.getElementById('pwdNewInput').value = '';
    document.getElementById('pwdConfirmInput').value = '';
    toast(t('toastPwdSaved'));
    await refresh();
  } catch (e) { toast(e.message); }
}

function parseSizeToMB(str) {
  if (!str) return null;
  const m = String(str).trim().match(/^([0-9]+(?:\.[0-9]+)?)\s*(GB|G|MB|M|KB|K)?$/i);
  if (!m) return null;
  const val = parseFloat(m[1]);
  const unit = (m[2] || 'G').toUpperCase();
  if (unit === 'G' || unit === 'GB') return val * 1024;
  if (unit === 'M' || unit === 'MB') return val;
  if (unit === 'K' || unit === 'KB') return val / 1024;
  return val;
}

async function api(path, body) {
  const opts = body !== undefined
    ? { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) }
    : { method: 'GET' };
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (res.status === 401 && data && data.auth_required && path !== '/panel/login') {
      showLoginOverlay();
    }
    const err = new Error(data.error || ('HTTP ' + res.status));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function renderStatus(s) {
  lastStatus = s;
  if (loginRequiredShown) hideLoginOverlay();

  const isLocal = !!s.is_local_client;
  const canManage = (s.can_manage !== undefined) ? !!s.can_manage : isLocal;
  const standalone = !!s.standalone;
  const caps = s.capabilities || { tun: true, system_proxy: true, winhttp: true, ca_install: true };
  const panelAuth = s.panel_auth || {};

  document.getElementById('remoteBanner').classList.toggle('show', !isLocal && !canManage);
  document.getElementById('caNotice').classList.toggle('show', canManage && !!caps.ca_install && !s.ca.installed);
  document.getElementById('defaultPwdNotice').classList.toggle(
    'show',
    standalone && canManage && !!s.config.allow_lan && !!panelAuth.using_default
  );
  const needTwfid = standalone && canManage && (!s.auth.has_twfid || s.auth.session_expired);
  const twfidNotice = document.getElementById('twfidNotice');
  twfidNotice.classList.toggle('show', needTwfid);
  if (needTwfid) {
    document.getElementById('twfidNoticeTitle').textContent = s.auth.has_twfid ? t('twfidNoticeExpiredTitle') : t('twfidNoticeTitle');
    document.getElementById('twfidNoticeBody').textContent = s.auth.has_twfid ? t('twfidNoticeExpiredBody') : t('twfidNoticeBody');
  }

  document.getElementById('btnLogout').style.display = (standalone && !isLocal && canManage) ? '' : 'none';
  document.getElementById('btnShutdown').style.display = (standalone && canManage) ? '' : 'none';

  // Platform capability visibility
  document.getElementById('tunRow').style.display = caps.tun ? '' : 'none';
  document.getElementById('sysProxyRow').style.display = caps.system_proxy ? '' : 'none';
  document.getElementById('winhttpRow').style.display = caps.winhttp ? '' : 'none';

  // Log card & SSE stream lifecycle
  const logCard = document.getElementById('logCard');
  if (canManage) {
    logCard.style.display = '';
    startLogStream();
  } else {
    logCard.style.display = 'none';
    stopLogStream();
  }

  // Top status pill
  const top = document.getElementById('topStatus');
  if (s.auth.login_in_progress) {
    top.innerHTML = '<span class="pill warn">' + t('stWaitLogin') + '</span>';
  } else if (!s.auth.has_twfid) {
    top.innerHTML = '<span class="pill err">' + t('stNoLogin') + '</span>';
  } else if (s.auth.session_expired) {
    top.innerHTML = '<span class="pill err">' + t('stExpired') + '</span>';
  } else {
    top.innerHTML = '<span class="pill ok">' + t('stRunning', { mode: modeName(s.config.mode) }) + '</span>';
  }

  // Modes & Prominent Proxy Address
  document.getElementById('modeBadge').textContent = modeName(s.config.mode);
  const localProxyAddr = '127.0.0.1:' + s.config.proxy_port;
  document.getElementById('heroProxyAddr').textContent = localProxyAddr;
  const heroSub = document.getElementById('heroProxySub');
  if (!s.proxy_running) {
    if (s.clash_bridge_active) {
      heroSub.textContent = currentLang === 'en' ? 'Clash Loopback Bridge Active' : 'Clash 回环接力中 (仅本机)';
    } else {
      heroSub.textContent = currentLang === 'en' ? 'Proxy Mode OFF' : '代理模式已关闭';
    }
  } else if (s.config.allow_lan && s.lan_ips && s.lan_ips.length) {
    heroSub.textContent = 'HTTP / HTTPS · LAN: ' + s.lan_ips[0] + ':' + s.config.proxy_port;
  } else {
    heroSub.textContent = 'HTTP / HTTPS';
  }
  document.querySelectorAll('.mode-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.mode === s.config.mode);
    btn.disabled = !canManage;
  });

  const chkDirectPass = document.getElementById('chkDirectPass');
  chkDirectPass.checked = !!s.config.direct_passthrough;
  chkDirectPass.disabled = !canManage;

  // Work modes & Switches
  const proxyRunning = !!s.proxy_running;
  const chkProxy = document.getElementById('chkProxyMode');
  chkProxy.checked = !!s.config.proxy_enabled;
  chkProxy.disabled = !canManage;

  const tun = s.tun_status || {};
  const chkTun = document.getElementById('chkTunMode');
  chkTun.checked = !!(tun.running || tun.desired_enabled || tun.standby_for_clash);
  chkTun.disabled = !canManage || !caps.tun;
  const tunAdminBadge = document.getElementById('tunAdminBadge');
  tunAdminBadge.className = 'pill ' + (s.is_admin ? 'ok' : 'warn');
  tunAdminBadge.textContent = s.is_admin ? t('tunAdminOk') : t('tunAdminNeed');

  const tunMetaBox = document.getElementById('tunMetaBox');
  if (tun.running || tun.standby_for_clash || tun.clash_tun_active || (tun.virtual_nic_count > 0) || tun.error) {
    let metaParts = [];
    if (tun.standby_for_clash) {
      metaParts.push(t('tunMetaStandby', { clash: (tun.clash_tun_names || []).join(', ') || 'Clash', port: s.config.proxy_port }));
    } else if (tun.running) {
      metaParts.push(t('tunMetaActive', {
        name: tun.adapter_name || 'STU-WebVPN',
        ip: tun.ipv4 || '198.19.254.1/30',
        dns: tun.dns_v4 || '198.19.254.2',
        phys: tun.primary_phys_name ? (tun.primary_phys_name + (tun.primary_phys_ip ? ' (' + tun.primary_phys_ip + ')' : '')) : '-',
        tw: tun.tcp_webvpn_count || 0,
        td: tun.tcp_direct_count || 0,
        ud: tun.udp_direct_count || 0
      }));
      if (tun.clash_tun_active) {
        metaParts.push(t('tunMetaClashWarn', { clash: (tun.clash_tun_names || []).join(', ') || 'Clash' }));
      }
    } else if (tun.clash_tun_active) {
      if (s.proxy_running || s.clash_bridge_active) {
        metaParts.push(t('tunMetaStandby', { clash: (tun.clash_tun_names || []).join(', ') || 'Clash', port: s.config.proxy_port }));
      } else {
        metaParts.push(t('tunMetaClashDetected', { clash: (tun.clash_tun_names || []).join(', ') || 'Clash', port: s.config.proxy_port }));
      }
    }
    if (tun.virtual_nic_names && tun.virtual_nic_names.length) {
      metaParts.push(t('tunMetaVirtWarn', { virts: tun.virtual_nic_names.join(', ') }));
    }
    if (tun.error) {
      metaParts.push(' | Error: ' + tun.error);
    }
    tunMetaBox.style.display = 'block';
    tunMetaBox.textContent = metaParts.join('');
  } else {
    tunMetaBox.style.display = 'none';
  }

  const chkSys = document.getElementById('chkSysProxy');
  chkSys.checked = !!s.system_proxy_active;
  chkSys.disabled = !canManage || !proxyRunning || !caps.system_proxy;
  const sysHint = document.getElementById('sysProxyHint');
  if (!proxyRunning) {
    sysHint.textContent = t('sysProxyNeedProxyHint');
    sysHint.className = 'sub';
  } else if (s.system_proxy_occupied && !s.system_proxy_active) {
    sysHint.textContent = t('sysProxyOccupiedHint', { ext: s.system_proxy_external || 'Other' });
    sysHint.className = 'sub warn-inline';
  } else {
    sysHint.textContent = t('sysProxyNormalHint', { port: s.config.proxy_port });
    sysHint.className = 'sub';
  }

  const chkWinHTTP = document.getElementById('chkWinHTTP');
  chkWinHTTP.checked = !!s.winhttp_proxy_active;
  chkWinHTTP.disabled = !canManage || !caps.winhttp || (!proxyRunning && !s.winhttp_proxy_active);

  const chkLAN = document.getElementById('chkAllowLAN');
  chkLAN.checked = !!s.config.allow_lan;
  chkLAN.disabled = !canManage;

  const chkAcad = document.getElementById('chkAcademic');
  chkAcad.checked = !!s.config.include_academic;
  chkAcad.disabled = !canManage;

  // LAN guide
  const lanGuide = document.getElementById('lanGuide');
  if (s.config.allow_lan) {
    lanGuide.style.display = 'block';
    const ips = (s.lan_ips && s.lan_ips.length) ? s.lan_ips : ['<LAN-IP>'];
    const primaryIP = ips[0];
    const caLink = 'http://' + primaryIP + ':' + s.config.control_port + '/ca.crt';
    const pacLink = 'http://' + primaryIP + ':' + s.config.control_port + '/proxy.pac';
    document.getElementById('lanDetails').innerHTML =
      '<div>' + t('lanIPsLabel') + ips.map(ip => '<code>' + ip + '</code>').join(' ') + '</div>' +
      '<ol>' +
      '<li>' + t('lanStep1', { ip: primaryIP, port: s.config.proxy_port, pac: pacLink }) + '</li>' +
      '<li>' + t('lanStep2', { ca: caLink }) + '</li>' +
      '<li>' + t('lanStep3') + '</li>' +
      '</ol>';
  } else {
    lanGuide.style.display = 'none';
  }

  // WebVPN Auth
  const authBadge = document.getElementById('authBadge');
  if (s.auth.login_in_progress) {
    authBadge.className = 'pill warn'; authBadge.textContent = t('authLogging');
  } else if (!s.auth.has_twfid || s.auth.session_expired) {
    authBadge.className = 'pill err'; authBadge.textContent = s.auth.has_twfid ? t('authExpired') : t('authUnset');
  } else {
    authBadge.className = 'pill ok'; authBadge.textContent = t('authValid');
  }
  document.getElementById('twfidVal').textContent = s.auth.masked_twfid;
  document.getElementById('keepaliveInfo').textContent = s.auth.last_time + ' · ' + s.auth.last_result;
  document.getElementById('keepaliveCounts').textContent = t('kaCounts', {
    ok: s.auth.keepalive_ok,
    fail: s.auth.keepalive_fail,
    auto: s.auth.auto_login_ok
  });
  const ssoKeyEl = document.getElementById('ssoRowKey');
  const ssoValEl = document.getElementById('ssoRowVal');
  if (s.sso && (s.sso.enabled || s.sso.has_session)) {
    ssoKeyEl.style.display = '';
    ssoValEl.style.display = '';
    if (s.sso.paused) {
      ssoValEl.textContent = t('ssoPausedFmt', { sec: s.sso.paused_remaining_sec || 0 });
    } else if (s.sso.has_session) {
      ssoValEl.textContent = t('ssoSyncedFmt', { user: s.sso.username || s.sso.host, n: s.sso.inject_count || 0 });
    } else {
      ssoValEl.textContent = s.sso.last_result || t('ssoIdle');
    }
  } else {
    ssoKeyEl.style.display = 'none';
    ssoValEl.style.display = 'none';
  }
  const btnLogin = document.getElementById('btnLogin');
  btnLogin.style.display = standalone ? 'none' : '';
  btnLogin.disabled = !canManage || s.auth.login_in_progress;
  document.getElementById('btnKeepalive').disabled = !canManage;
  document.getElementById('btnSaveTWFID').disabled = !canManage;
  document.getElementById('twfidInput').disabled = !canManage;
  document.getElementById('authNote').textContent = standalone ? t('authNoteStandalone') : t('authNote');
  document.getElementById('trafficNote').textContent = standalone ? t('trafficNoteStandalone') : t('trafficNote');
  document.getElementById('manualTwfidSummary').textContent = standalone ? t('sumStandaloneTWFID') : t('sumManualTWFID');
  document.getElementById('autoPopupRow').style.display = standalone ? 'none' : '';
  if (standalone && (!s.auth.has_twfid || s.auth.session_expired) && !standaloneTwfidAutoOpened) {
    document.getElementById('manualTwfidDetails').open = true;
    standaloneTwfidAutoOpened = true;
  }

  // Proxy Traffic & Stats
  const psBadge = document.getElementById('proxyStatsBadge');
  const proxyActive = !!(s.proxy_running || s.clash_bridge_active || (s.tun_status && s.tun_status.running));
  psBadge.className = 'pill ' + (proxyActive ? 'ok' : 'info');
  psBadge.textContent = proxyActive ? t('proxyStatsActive') : t('proxyStatsIdle');

  const pUp = s.traffic.proxy_up_text || s.traffic.up_text || '0 B';
  const pDown = s.traffic.proxy_down_text || s.traffic.down_text || '0 B';
  const hasDirect = (s.traffic.direct_up_bytes || 0) > 0 || (s.traffic.direct_down_bytes || 0) > 0;
  document.getElementById('proxyTraffic').textContent = hasDirect
    ? ('WebVPN ↑ ' + pUp + ' / ↓ ' + pDown + ' · 直连 ↑ ' + s.traffic.direct_up_text + ' / ↓ ' + s.traffic.direct_down_text)
    : ('↑ ' + pUp + ' / ↓ ' + pDown);
  document.getElementById('reqStats').textContent = t('reqStatsFmt', {
    p: s.stats.proxied,
    d: s.stats.direct,
    b: s.stats.blocked || 0,
    w: s.stats.websocket,
    addr: s.proxy_addr || (s.proxy_running ? ('127.0.0.1:' + s.config.proxy_port) : 'OFF')
  });

  // CA
  const caBadge = document.getElementById('caBadge');
  const btnInstallCA = document.getElementById('btnInstallCA');
  const btnUninstallCA = document.getElementById('btnUninstallCA');
  const btnDownloadCA = document.getElementById('btnDownloadCA');
  const caManualGuide = document.getElementById('caManualGuide');
  if (caps.ca_install) {
    caBadge.className = 'pill ' + (s.ca.installed ? 'ok' : 'warn');
    caBadge.textContent = s.ca.installed ? t('caInstalled') : t('caNotInstalled');
    btnInstallCA.style.display = '';
    btnUninstallCA.style.display = '';
    btnInstallCA.disabled = !canManage;
    btnUninstallCA.disabled = !canManage;
    btnDownloadCA.textContent = t('btnDownloadCA');
    caManualGuide.style.display = 'none';
  } else {
    caBadge.className = 'pill info';
    caBadge.textContent = t('caManualBadge');
    btnInstallCA.style.display = 'none';
    btnUninstallCA.style.display = 'none';
    btnDownloadCA.textContent = t('btnDownloadCAPlain');
    caManualGuide.style.display = 'block';
    caManualGuide.innerHTML = (s.platform === 'darwin') ? t('caManualDarwin') : t('caManualLinux');
  }
  document.getElementById('caThumb').textContent = s.ca.thumbprint || '-';

  // Advanced / Clash inputs
  const chkUseUpstream = document.getElementById('chkUseUpstream');
  chkUseUpstream.checked = !!s.config.use_upstream_proxy;
  chkUseUpstream.disabled = !canManage;
  const upInput = document.getElementById('upstreamInput');
  if (document.activeElement !== upInput) upInput.value = s.config.upstream_proxy || '';
  const kaInput = document.getElementById('keepaliveSec');
  if (document.activeElement !== kaInput) kaInput.value = s.config.keepalive_interval;
  document.getElementById('chkAutoPopup').checked = !!s.config.auto_login_popup;
  document.getElementById('chkAutoPopup').disabled = !canManage;
  document.getElementById('dataDir').textContent = s.data_dir || '-';

  // Panel password section (standalone only)
  const pwdSec = document.getElementById('panelPwdSection');
  if (standalone && canManage) {
    pwdSec.style.display = 'block';
    const overridden = !!panelAuth.overridden_by_env_or_flag;
    document.getElementById('panelPwdNote').textContent = overridden ? t('panelPwdOverridden') : t('panelPwdNote');
    document.getElementById('pwdCurInput').disabled = overridden;
    document.getElementById('pwdNewInput').disabled = overridden;
    document.getElementById('pwdConfirmInput').disabled = overridden;
    document.getElementById('btnSavePwd').disabled = overridden;
  } else {
    pwdSec.style.display = 'none';
  }

  const bypassInput = document.getElementById('bypassInput');
  if (document.activeElement !== bypassInput) {
    bypassInput.value = (s.config.bypass_domains || []).join(', ');
  }
  const abList = s.auto_bypass_hosts || [];
  const abBox = document.getElementById('autoBypassBox');
  const abEl = document.getElementById('autoBypassList');
  if (abList.length > 0) {
    abBox.style.display = 'block';
    abEl.innerHTML = '';
    for (const item of abList) {
      const wrap = document.createElement('span');
      wrap.className = 'pill warn';
      wrap.textContent = item.host + ' (' + item.reason + ') ';
      if (canManage) {
        const pinBtn = document.createElement('button');
        pinBtn.className = 'chip';
        pinBtn.style.marginLeft = '4px';
        pinBtn.style.padding = '1px 6px';
        pinBtn.textContent = t('btnPinBypass');
        pinBtn.onclick = () => pinBypassHost(item.host);
        wrap.appendChild(pinBtn);
      }
      abEl.appendChild(wrap);
    }
  } else {
    abBox.style.display = 'none';
  }

  const tfList = s.tls_failed_hosts || [];
  const tfBox = document.getElementById('tlsFailedBox');
  const tfEl = document.getElementById('tlsFailedList');
  if (tfList.length > 0 && canManage) {
    tfBox.style.display = 'block';
    tfEl.innerHTML = '';
    for (const item of tfList) {
      const wrap = document.createElement('span');
      wrap.className = 'pill warn';
      wrap.textContent = item.host + ' (' + item.count + 'x) ';
      const pinBtn = document.createElement('button');
      pinBtn.className = 'chip';
      pinBtn.style.marginLeft = '4px';
      pinBtn.style.padding = '1px 6px';
      pinBtn.textContent = t('btnPinBypass');
      pinBtn.onclick = () => pinBypassHost(item.host);
      wrap.appendChild(pinBtn);
      tfEl.appendChild(wrap);
    }
  } else {
    tfBox.style.display = 'none';
  }
}

async function refresh() {
  try {
    const s = await api('/status');
    renderStatus(s);
  } catch (e) {}
}

async function setMode(mode) {
  try {
    await api('/mode', { mode });
    toast(t('toastMode', { mode: modeName(mode) }));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function toggleProxyMode(enable) {
  try {
    await api('/settings', { proxy_enabled: enable });
    toast(enable ? t('toastProxyOn') : t('toastProxyOff'));
    await refresh();
  } catch (e) {
    toast(e.message);
    await refresh();
  }
}

async function toggleTunMode(enable) {
  const chk = document.getElementById('chkTunMode');
  chk.disabled = true;
  try {
    const r = await api('/settings', { tun_enabled: enable });
    if (r && r.elevating) {
      toast(t('toastTunElevating'));
      setTimeout(refresh, 1800);
      return;
    }
    toast(enable ? t('toastTunOn') : t('toastTunOff'));
    await refresh();
  } catch (e) {
    toast(e.message);
    await refresh();
  }
}

async function toggleSysProxy(enable) {
  try {
    await api('/settings', { system_proxy: enable });
    toast(enable ? t('toastSysOn') : t('toastSysOff'));
    await refresh();
  } catch (e) {
    toast(e.message);
    await refresh();
  }
}

async function toggleWinHTTP(enable) {
  const chk = document.getElementById('chkWinHTTP');
  chk.disabled = true;
  try {
    await api('/settings', { winhttp_proxy: enable });
    toast(enable ? t('toastWinHTTPOn') : t('toastWinHTTPOff'));
    await refresh();
  } catch (e) {
    toast(e.message);
    await refresh();
  }
}

async function toggleAllowLAN(enable) {
  try {
    await api('/settings', { allow_lan: enable });
    toast(enable ? t('toastLANOn') : t('toastLANOff'));
    setTimeout(refresh, 300);
  } catch (e) {
    toast(e.message);
    await refresh();
  }
}

async function saveSetting(payload) {
  try {
    await api('/settings', payload);
    toast(t('toastSaved'));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function saveUpstream() {
  const val = document.getElementById('upstreamInput').value.trim();
  await saveSetting({ upstream_proxy: val });
}

async function saveKeepaliveSec() {
  const n = parseInt(document.getElementById('keepaliveSec').value, 10);
  if (isNaN(n) || n < 0) { toast(t('toastBadSec')); return; }
  await saveSetting({ keepalive_interval: n });
}

async function saveTWFID() {
  const val = document.getElementById('twfidInput').value.trim();
  if (!val) { toast(t('toastPasteTWFID')); return; }
  try {
    await api('/twfid', { twfid: val });
    document.getElementById('twfidInput').value = '';
    toast(t('toastTWFIDSaved'));
    await refresh();
    setTimeout(refresh, 1500);
  } catch (e) { toast(e.message); }
}

async function triggerLogin() {
  try {
    const r = await api('/login', {});
    toast(r.started ? t('toastLoginStarted') : t('toastLoginRunning'));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function triggerKeepalive() {
  try {
    const r = await api('/keepalive', {});
    toast(r.ok ? t('toastKAOk') : t('toastKAFail'));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function certAction(act) {
  try {
    await api('/cert/' + act, {});
    toast(act === 'install' ? t('toastCAInstalled') : t('toastCAUninstalled'));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function saveBypassDomains() {
  const raw = document.getElementById('bypassInput').value || '';
  const list = raw.split(/[\s,;]+/).map(s => s.trim()).filter(Boolean);
  await saveSetting({ bypass_domains: list });
}

async function pinBypassHost(host) {
  try {
    await api('/bypass/pin', { host });
    toast(t('toastPinBypass', { host }));
    await refresh();
  } catch (e) { toast(e.message); }
}

async function clearAutoBypass() {
  try {
    await api('/bypass/clear', {});
    toast(t('toastClearAutoBypass'));
    await refresh();
  } catch (e) { toast(e.message); }
}

// ---- Live Log Terminal (SSE) ----
const LOG_MAX_ROWS = 400;
let logBuffer = [];
let logFilter = 'all';
let logES = null;
let logStreamStarted = false;

function updateLogBadge() {
  const badge = document.getElementById('logConnBadge');
  if (logConnState === 'open') {
    badge.className = 'pill ok'; badge.textContent = t('logLive');
  } else if (logConnState === 'error') {
    badge.className = 'pill warn'; badge.textContent = t('logReconn');
  } else if (logConnState === 'unavail') {
    badge.className = 'pill err'; badge.textContent = t('logUnavail');
  } else {
    badge.className = 'pill info'; badge.textContent = t('loading');
  }
}

function matchesLogFilter(e) {
  if (logFilter === 'webvpn' && e.tag !== 'WEBVPN' && e.tag !== 'WS') return false;
  if (logFilter === 'direct' && e.tag !== 'DIRECT') return false;
  if (logFilter === 'block' && e.tag !== 'BLOCK') return false;
  if (logFilter === 'tun' && e.tag !== 'TUN') return false;
  if (logFilter === 'sys' && e.tag !== 'SYS' && e.tag !== 'AUTH' && e.tag !== 'CAMPUS' && e.tag !== 'TUN' && e.level !== 'warn' && e.level !== 'err') return false;
  const kw = (document.getElementById('logSearch').value || '').trim().toLowerCase();
  if (kw && !e.message.toLowerCase().includes(kw) && !e.tag.toLowerCase().includes(kw)) return false;
  return true;
}

function buildLogRow(e) {
  const row = document.createElement('div');
  row.className = 'log-line lvl-' + (e.level || 'info');

  const tm = document.createElement('span');
  tm.className = 'log-time';
  tm.textContent = e.time || '';

  const tag = document.createElement('span');
  tag.className = 'log-tag tag-' + (e.tag || 'SYS');
  tag.textContent = e.tag || 'SYS';

  const msg = document.createElement('span');
  msg.className = 'log-msg';
  msg.textContent = e.message || '';

  row.appendChild(tm);
  row.appendChild(tag);
  row.appendChild(msg);
  return row;
}

function rerenderLogs() {
  const term = document.getElementById('logTerm');
  term.innerHTML = '';
  const frag = document.createDocumentFragment();
  let count = 0;
  for (const e of logBuffer) {
    if (!matchesLogFilter(e)) continue;
    frag.appendChild(buildLogRow(e));
    count++;
  }
  if (count === 0) {
    const empty = document.createElement('div');
    empty.className = 'log-line lvl-info';
    empty.innerHTML = '<span class="log-msg">' + t('logEmpty') + '</span>';
    frag.appendChild(empty);
  }
  term.appendChild(frag);
  if (document.getElementById('chkAutoScroll').checked) {
    term.scrollTop = term.scrollHeight;
  }
}

function appendLogEntry(e) {
  if (!e || !e.id) return;
  if (logBuffer.length && logBuffer[logBuffer.length - 1].id >= e.id) return;
  logBuffer.push(e);
  if (logBuffer.length > LOG_MAX_ROWS) {
    logBuffer.shift();
  }
  if (document.getElementById('chkPauseLog').checked) return;
  if (!matchesLogFilter(e)) return;

  const term = document.getElementById('logTerm');
  if (term.children.length === 1 && !term.children[0].querySelector('.log-tag')) {
    term.innerHTML = '';
  }
  term.appendChild(buildLogRow(e));
  while (term.children.length > LOG_MAX_ROWS) {
    term.removeChild(term.firstChild);
  }
  if (document.getElementById('chkAutoScroll').checked) {
    term.scrollTop = term.scrollHeight;
  }
}

function setLogFilter(f) {
  logFilter = f;
  document.querySelectorAll('#logCard .chip').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.filter === f);
  });
  rerenderLogs();
}

async function clearLogs() {
  logBuffer = [];
  rerenderLogs();
  try { await api('/logs/clear', {}); } catch (e) {}
}

function stopLogStream() {
  if (logES) {
    try { logES.close(); } catch (e) {}
    logES = null;
  }
  logStreamStarted = false;
  logConnState = 'init';
}

function startLogStream() {
  if (logStreamStarted) return;
  logStreamStarted = true;
  try {
    logES = new EventSource('/logs/stream');
    logES.onopen = () => { logConnState = 'open'; updateLogBadge(); };
    logES.onmessage = (ev) => {
      try { appendLogEntry(JSON.parse(ev.data)); } catch (e) {}
    };
    logES.onerror = () => { logConnState = 'error'; updateLogBadge(); };
  } catch (e) {
    logConnState = 'unavail'; updateLogBadge();
  }
}

document.getElementById('chkPauseLog').addEventListener('change', (ev) => {
  if (!ev.target.checked) rerenderLogs();
});

applyStaticI18n();
refresh();
setInterval(() => {
  if (!loginRequiredShown) refresh();
}, 3000);
</script>
</body>
</html>
`
