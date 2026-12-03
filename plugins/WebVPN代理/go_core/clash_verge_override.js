// Clash Verge 全局扩展脚本：
// - 新增顶部总开关代理组「STU-WebVPN-Switch」（默认选中 STU-WebVPN-Auto 自动容灾）：
//     1) STU-WebVPN-Auto -> 自动容灾（本地代理/回环接力开启时走 WebVPN，未开软件或关闭代理+TUN 时自动回落为 DIRECT）
//     2) DIRECT          -> 强制直连
//     3) STU-WebVPN      -> 强制走本地 STU WebVPN 代理 (127.0.0.1:18118)
// - 国内网站 / 校内域名与内网 IP / HuggingFace 大文件 CDN (*.hf.co) -> 统一指向 STU-WebVPN-Switch
// - Clash 原订阅中的境外网站规则（YouTube、Google、HuggingFace 主站等）-> 保持走 Clash 远端节点
// - 校园网认证门户 (a.stu.edu.cn, 1.1.1.2)、WebVPN 门户 (webvpn.stu.edu.cn) 与公共 DNS -> 强制 DIRECT
//
// 使用方法：Clash Verge -> 订阅 -> 编辑全局扩展脚本 -> 粘贴本文件内容并保存

function main(config) {
  const WEBVPN_NODE = "STU-WebVPN";
  const SWITCH_GROUP = "STU-WebVPN-Switch";
  const AUTO_GROUP = "STU-WebVPN-Auto";

  // 0. 强制将校园网认证域名 a.stu.edu.cn 静态映射为 1.1.1.2：
  //    学校把 1.1.1.2 (公网归属 Cloudflare / 非 CN GeoIP) 用作校内认证网关，
  //    会导致 Clash DNS 的 fallback-filter 误判为海外污染 IP 并丢弃/解析失败，从而触发 ERR_CONNECTION_ABORTED。
  config.hosts = config.hosts || {};
  config.hosts["a.stu.edu.cn"] = "1.1.1.2";
  config.dns = config.dns || {};
  config.dns["use-hosts"] = true;
  if (!Array.isArray(config.dns["fake-ip-filter"])) {
    config.dns["fake-ip-filter"] = [];
  }
  for (const domain of [
    "a.stu.edu.cn",
    "webvpn.stu.edu.cn",
    "*.webvpn.stu.edu.cn",
    "+.stun.*.*",
    "+.stun.*.*.*",
    "+.stun.*.*.*.*",
    "localhost.ptlogin2.qq.com",
    "localhost.sec.qq.com",
  ]) {
    if (!config.dns["fake-ip-filter"].includes(domain)) {
      config.dns["fake-ip-filter"].push(domain);
    }
  }

  // 1. 注册本地 STU WebVPN 前置代理节点（SOCKS5 混合端口 + 开启 UDP，游戏/语音/STUN UDP 直接交由本地插件直连透传，不再被 HTTP 节点吞包）
  config.proxies = config.proxies || [];
  const weNodeIdx = config.proxies.findIndex((p) => p && p.name === WEBVPN_NODE);
  const weNodeCfg = {
    name: WEBVPN_NODE,
    type: "socks5",
    server: "127.0.0.1",
    port: 18118,
    udp: true,
  };
  if (weNodeIdx >= 0) {
    config.proxies[weNodeIdx] = weNodeCfg;
  } else {
    config.proxies.push(weNodeCfg);
  }

  config["proxy-groups"] = config["proxy-groups"] || [];

  const reservedGroups = new Set([SWITCH_GROUP, AUTO_GROUP]);

  // 3. 将总开关 STU-WebVPN-Switch 加入所有手动选择 (select) 代理组（第 2 位）
  //    这样只要在顶部的 STU-WebVPN-Switch 切到 DIRECT，所有选了它的分组也会一键恢复直连
  for (const group of config["proxy-groups"]) {
    if (!group || !group.name || reservedGroups.has(group.name)) continue;
    if (group.type !== "select") continue;

    group.proxies = group.proxies || [];
    if (!group.proxies.includes(SWITCH_GROUP)) {
      const insertIdx = group.proxies.length > 0 ? 1 : 0;
      group.proxies.splice(insertIdx, 0, SWITCH_GROUP);
    }
  }

  // 4. 按展示顺序往最顶部插入：STU-WebVPN-Switch（总开关，默认 STU-WebVPN-Auto）、STU-WebVPN-Auto（自动回落）
  if (!config["proxy-groups"].some((g) => g.name === AUTO_GROUP)) {
    config["proxy-groups"].unshift({
      name: AUTO_GROUP,
      type: "fallback",
      proxies: [WEBVPN_NODE, "DIRECT"],
      url: "http://connect.rom.miui.com/generate_204",
      interval: 10,
      timeout: 1500,
      lazy: false,
    });
  }

  if (!config["proxy-groups"].some((g) => g.name === SWITCH_GROUP)) {
    config["proxy-groups"].unshift({
      name: SWITCH_GROUP,
      type: "select",
      proxies: [AUTO_GROUP, "DIRECT", WEBVPN_NODE],
    });
  }

  // 5. 改写原订阅中的国内 DIRECT 规则为 STU-WebVPN-Switch（保留所有境外规则与本机/LAN 规则）
  //    由于 STU-WebVPN 现已改为 SOCKS5 (udp: true)，所有命中国内/校园规则的 TCP 与 UDP 都可统一交由本地插件分流：
  //    - 浏览器 HTTP/HTTPS -> 走 WebVPN（QUIC UDP 443 由插件主动抑制以回落 TCP 443）
  //    - 非 HTTP TCP 与游戏/STUN UDP -> 由插件直接绑定物理网卡直连透传，不再堵塞
  const origRules = config.rules || [];
  let hasGeoipCn = false;

  const rewrittenRules = origRules.map((rule) => {
    if (typeof rule !== "string") return rule;
    const parts = rule.split(",").map((s) => s.trim());
    if (parts.length < 3) return rule;

    const ruleType = parts[0].toUpperCase();
    const matchVal = parts[1];
    const target = parts[2];

    if (ruleType === "GEOIP" && matchVal.toUpperCase() === "CN") {
      hasGeoipCn = true;
    }

    // 只把原本走 DIRECT 的国内分流规则改写为总开关，境外代理组规则原封不动
    if (target.toUpperCase() !== "DIRECT") {
      return rule;
    }

    // 保留本机回环、链路本地、LAN、进程直连、WebVPN 门户与校园网认证页直连
    const upperVal = matchVal.toUpperCase();
    if (
      ruleType === "PROCESS-NAME" ||
      (ruleType === "GEOIP" && upperVal === "LAN") ||
      (ruleType === "GEOSITE" && upperVal === "PRIVATE") ||
      upperVal.startsWith("127.") ||
      upperVal.startsWith("169.254.") ||
      upperVal.startsWith("224.") ||
      upperVal.startsWith("255.") ||
      upperVal.startsWith("::1") ||
      upperVal.startsWith("FE80:") ||
      upperVal.includes("WEBVPN.STU.EDU.CN") ||
      upperVal === "A.STU.EDU.CN" ||
      upperVal.startsWith("1.1.1.2")
    ) {
      return rule;
    }

    parts[2] = SWITCH_GROUP;
    return parts.join(",");
  });

  // 如果原订阅没有 GEOIP,CN 规则，在 MATCH 之前自动补上国内域名与 CN IP 走总开关
  if (!hasGeoipCn) {
    const matchIdx = rewrittenRules.findIndex(
      (r) => typeof r === "string" && r.trim().toUpperCase().startsWith("MATCH,")
    );
    const cnFallback = [
      `DOMAIN-SUFFIX,cn,${SWITCH_GROUP}`,
      `GEOIP,CN,${SWITCH_GROUP}`,
    ];
    if (matchIdx >= 0) {
      rewrittenRules.splice(matchIdx, 0, ...cnFallback);
    } else {
      rewrittenRules.push(...cnFallback);
    }
  }

  // 6. 在规则最顶部插入防死循环、公共 DNS、认证门户/验证组件/游戏反作弊直连、校内及 HuggingFace CDN 规则
  const topRules = [
    "DOMAIN-SUFFIX,webvpn.stu.edu.cn,DIRECT",
    "PROCESS-NAME,webvpn_proxy.exe,DIRECT",
    "PROCESS-NAME,STU-webvpn4all.exe,DIRECT",
    // 游戏反作弊组件（如腾讯 ACE/TenProtect）始终直连
    "PROCESS-NAME,SGuard64.exe,DIRECT",
    "PROCESS-NAME,SGuardSvc64.exe,DIRECT",
    "PROCESS-NAME,ACE-Tray.exe,DIRECT",
    // 国内公共 DNS 直连，避免 Clash respect-rules 时自身 DNS 经 SOCKS5 UDP 绕路
    "IP-CIDR,223.5.5.5/32,DIRECT,no-resolve",
    "IP-CIDR,223.6.6.6/32,DIRECT,no-resolve",
    "IP-CIDR,119.29.29.29/32,DIRECT,no-resolve",
    "IP-CIDR,114.114.114.114/32,DIRECT,no-resolve",
    "IP-CIDR,180.76.76.76/32,DIRECT,no-resolve",
    "DOMAIN,a.stu.edu.cn,DIRECT",
    "IP-CIDR,1.1.1.2/32,DIRECT,no-resolve",
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR,198.19.0.0/16,DIRECT,no-resolve",
    // 第三方人机验证组件（极验）直连：避免经 WebVPN 改写导致验证弹窗 CSS 丢失，也减少共享出口触发高风险验证
    "DOMAIN-SUFFIX,geetest.com,DIRECT",
    "DOMAIN-SUFFIX,geevisit.com,DIRECT",
    // Windows Update 极小元数据签发接口（微软证书固定，仅几 KB；大体积补丁包 download.windowsupdate.com 仍走 WebVPN）
    "DOMAIN,fe3cr.delivery.mp.microsoft.com,DIRECT",
    "DOMAIN,fe3.delivery.mp.microsoft.com,DIRECT",
    "DOMAIN,fe2.update.microsoft.com,DIRECT",
    `DOMAIN-SUFFIX,stu.edu.cn,${SWITCH_GROUP}`,
    `DOMAIN-SUFFIX,hf.co,${SWITCH_GROUP}`,
    `DOMAIN-SUFFIX,steamcontent.com,${SWITCH_GROUP}`,
    `DOMAIN-SUFFIX,dl.steam.clngaa.com,${SWITCH_GROUP}`,
    `DOMAIN-SUFFIX,st.dl.eccdnx.com,${SWITCH_GROUP}`,
    `DOMAIN-SUFFIX,st.dl.bscstorage.net,${SWITCH_GROUP}`,
    `IP-CIDR,10.0.0.0/8,${SWITCH_GROUP},no-resolve`,
    `IP-CIDR,192.168.0.0/16,${SWITCH_GROUP},no-resolve`,
    `IP-CIDR,172.16.0.0/12,${SWITCH_GROUP},no-resolve`,
  ];

  const finalRules = [...topRules];
  for (const r of rewrittenRules) {
    if (!finalRules.includes(r)) {
      finalRules.push(r);
    }
  }
  config.rules = finalRules;

  return config;
}
