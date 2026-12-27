package router

import (
	"encoding/json"
	"fmt"
	"net"
	"strings"

	"stu-webvpn4all/internal/config"
)

type RouteDecision int

const (
	RouteBypass RouteDecision = iota // 关键基础设施/认证门户/本地回环：始终直连放行
	RouteWebVPN                      // 符合分流规则且支持 WebVPN 协议时走 WebVPN
	RouteDirect                      // 走直连规则且直连开关开启：直连透传
	RouteBlock                       // 走直连规则且直连开关关闭：阻断，防消耗校园网流量
)

func (d RouteDecision) String() string {
	switch d {
	case RouteBypass:
		return "BYPASS"
	case RouteWebVPN:
		return "WEBVPN"
	case RouteDirect:
		return "DIRECT"
	case RouteBlock:
		return "BLOCK"
	default:
		return "UNKNOWN"
	}
}

type Router struct {
	cfg          config.Config
	networks     []*net.IPNet
	localSubnets []*net.IPNet
}

func New(cfg config.Config) *Router {
	r := &Router{cfg: cfg}
	for _, cidr := range cfg.ProxyCIDRs {
		if _, ipNet, err := net.ParseCIDR(strings.TrimSpace(cidr)); err == nil {
			r.networks = append(r.networks, ipNet)
		}
	}
	if cfg.BypassLocalLAN {
		r.localSubnets = DiscoverLocalLANSubnets()
	}
	return r
}

// NewWithLocalSubnets 供测试与自定义场景显式注入本机局域网网段（遵循 17..30 掩码过滤）。
func NewWithLocalSubnets(cfg config.Config, localCIDRs []string) *Router {
	r := &Router{cfg: cfg}
	for _, cidr := range cfg.ProxyCIDRs {
		if _, ipNet, err := net.ParseCIDR(strings.TrimSpace(cidr)); err == nil {
			r.networks = append(r.networks, ipNet)
		}
	}
	if cfg.BypassLocalLAN {
		for _, cidr := range localCIDRs {
			if _, ipNet, err := net.ParseCIDR(strings.TrimSpace(cidr)); err == nil {
				if filtered := filterLocalLANPrefix(ipNet); filtered != nil {
					r.localSubnets = append(r.localSubnets, filtered)
				}
			}
		}
	}
	return r
}

// IsLocalLAN 判断 host 是否为本机当前物理网卡所在局域网的 IPv4 地址（如家用路由器/NAS/手机热点网关）。
func (r *Router) IsLocalLAN(host string) bool {
	if len(r.localSubnets) == 0 {
		return false
	}
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	ip := net.ParseIP(h)
	if ip == nil {
		return false
	}
	ip4 := ip.To4()
	if ip4 == nil {
		return false
	}
	for _, sub := range r.localSubnets {
		if sub.Contains(ip4) {
			return true
		}
	}
	return false
}

func domainMatches(host, rule string) bool {
	h := strings.TrimRight(strings.ToLower(strings.TrimSpace(host)), ".")
	d := strings.TrimRight(strings.TrimLeft(strings.ToLower(strings.TrimSpace(rule)), "*."), ".")
	if h == "" || d == "" {
		return false
	}
	return h == d || strings.HasSuffix(h, "."+d)
}

// IsAlwaysBypass 绝不能走 WebVPN 的地址：回环、链路本地、WebVPN 门户及泛域名自身。
func (r *Router) IsAlwaysBypass(host string) bool {
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	if h == "" {
		return true
	}
	if h == "localhost" || h == "127.0.0.1" || h == "::1" || h == "0.0.0.0" {
		return true
	}
	if domainMatches(h, r.cfg.BaseDomain) {
		return true
	}
	if ip := net.ParseIP(h); ip != nil {
		if ip.IsLoopback() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() || ip.IsMulticast() || ip.IsUnspecified() {
			return true
		}
	}
	return false
}

// IsEssentialDirect 即使关闭“直连透传”开关也必须放行的核心地址：
// 本地回环、WebVPN 网关、校园网认证门户 (a.stu.edu.cn / 1.1.1.2) 及 WebVPN 登录人机验证。
func (r *Router) IsEssentialDirect(host string) bool {
	if r.IsAlwaysBypass(host) {
		return true
	}
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	for _, core := range []string{"1.1.1.2", "a.stu.edu.cn", "geetest.com", "geevisit.com"} {
		if domainMatches(h, core) {
			return true
		}
	}
	return false
}

// DecideDirectRule 返回直连规则下的处理动作（透传或阻断）。
func (r *Router) DecideDirectRule(host string) RouteDecision {
	if r.IsEssentialDirect(host) || r.cfg.DirectPassthrough {
		return RouteDirect
	}
	return RouteBlock
}

// Decide 综合分流规则与直连透传开关返回路由决策。
func (r *Router) Decide(host string) RouteDecision {
	if r.IsEssentialDirect(host) {
		return RouteBypass
	}
	if r.cfg.BypassLocalLAN && r.IsLocalLAN(host) {
		return RouteBypass
	}
	if r.ShouldProxy(host) {
		return RouteWebVPN
	}
	if r.cfg.DirectPassthrough {
		return RouteDirect
	}
	return RouteBlock
}

// ShouldProxy 判断目标 host 在当前分流规则下是否应该改写走 STU WebVPN。
// - direct: 全部直连返回 false
// - all: 除强制直连与 bypass_domains 外全部走 WebVPN
// - campus: 仅校内私网段、*.stu.edu.cn 及（可选）学术域名走 WebVPN
func (r *Router) ShouldProxy(host string) bool {
	mode, ok := config.NormalizeRule(r.cfg.Mode)
	if !ok {
		mode = config.ModeCampus
	}
	if mode == config.ModeDirect {
		return false
	}

	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	if r.IsAlwaysBypass(h) {
		return false
	}
	if r.cfg.BypassLocalLAN && r.IsLocalLAN(h) {
		return false
	}

	for _, rule := range r.cfg.BypassDomains {
		if domainMatches(h, rule) {
			return false
		}
	}

	if mode == config.ModeAll {
		return true
	}

	// campus 模式
	if ip := net.ParseIP(h); ip != nil {
		for _, ipNet := range r.networks {
			if ipNet.Contains(ip) {
				return true
			}
		}
		return false
	}

	for _, d := range r.cfg.ProxyDomains {
		if domainMatches(h, d) {
			return true
		}
	}
	if r.cfg.IncludeAcademic {
		for _, d := range r.cfg.AcademicDomains {
			if domainMatches(h, d) {
				return true
			}
		}
	}
	return false
}

// GeneratePAC 生成 Windows / 浏览器 / 手机可用的 PAC 脚本。
// proxyHost 通常为 "127.0.0.1" 或局域网 IP。
func (r *Router) GeneratePAC(proxyHost string) string {
	return r.GeneratePACWithSSO(proxyHost, nil)
}

// GeneratePACWithSSO 生成 PAC 脚本；当处于直连+透传模式且指定了 extraDirectProxyHosts（如 sso.stu.edu.cn）时，
// 仅将这些主机导入代理以完成定向 SSO 注入，其余流量保持 DIRECT。
func (r *Router) GeneratePACWithSSO(proxyHost string, extraDirectProxyHosts []string) string {
	mode, ok := config.NormalizeRule(r.cfg.Mode)
	if !ok {
		mode = config.ModeCampus
	}
	if proxyHost == "" {
		proxyHost = "127.0.0.1"
	}
	proxyTarget := fmt.Sprintf("PROXY %s:%d; DIRECT", proxyHost, r.cfg.ProxyPort)
	if mode == config.ModeDirect && r.cfg.DirectPassthrough {
		var extras []string
		for _, h := range extraDirectProxyHosts {
			clean := strings.TrimLeft(strings.ToLower(strings.TrimSpace(h)), "*.")
			if clean != "" {
				extras = append(extras, clean)
			}
		}
		if len(extras) == 0 {
			return "// Auto-generated by STU-WebVPN (mode=direct)\nfunction FindProxyForURL(url, host) {\n    return \"DIRECT\";\n}\n"
		}
		extrasJSON, _ := json.Marshal(extras)
		return fmt.Sprintf(`// Auto-generated by STU-WebVPN (mode=direct, sso-intercept)
function matchDomain(host, list) {
    host = host.toLowerCase();
    for (var i = 0; i < list.length; i++) {
        var d = list[i];
        if (host === d || dnsDomainIs(host, "." + d)) {
            return true;
        }
    }
    return false;
}

function FindProxyForURL(url, host) {
    host = host.toLowerCase();
    var ssoHosts = %s;
    if (matchDomain(host, ssoHosts)) {
        return "%s";
    }
    return "DIRECT";
}
`, string(extrasJSON), proxyTarget)
	}

	bypass := []string{strings.ToLower(r.cfg.BaseDomain)}
	for _, d := range r.cfg.BypassDomains {
		clean := strings.TrimLeft(strings.ToLower(strings.TrimSpace(d)), "*.")
		if clean != "" {
			bypass = append(bypass, clean)
		}
	}

	var domains []string
	for _, d := range r.cfg.ProxyDomains {
		clean := strings.TrimLeft(strings.ToLower(strings.TrimSpace(d)), "*.")
		if clean != "" {
			domains = append(domains, clean)
		}
	}
	if r.cfg.IncludeAcademic {
		for _, d := range r.cfg.AcademicDomains {
			clean := strings.TrimLeft(strings.ToLower(strings.TrimSpace(d)), "*.")
			if clean != "" {
				domains = append(domains, clean)
			}
		}
	}

	var ipChecks []string
	for _, ipNet := range r.networks {
		if ip4 := ipNet.IP.To4(); ip4 != nil && len(ipNet.Mask) == 4 {
			maskIP := net.IPv4(ipNet.Mask[0], ipNet.Mask[1], ipNet.Mask[2], ipNet.Mask[3])
			ipChecks = append(ipChecks, fmt.Sprintf(`isInNet(host, "%s", "%s")`, ip4.String(), maskIP.String()))
		}
	}
	ipExpr := "false"
	if len(ipChecks) > 0 {
		ipExpr = strings.Join(ipChecks, " || ")
	}

	var localLANChecks []string
	if r.cfg.BypassLocalLAN {
		for _, sub := range r.localSubnets {
			if ip4 := sub.IP.To4(); ip4 != nil && len(sub.Mask) == 4 {
				maskIP := net.IPv4(sub.Mask[0], sub.Mask[1], sub.Mask[2], sub.Mask[3])
				localLANChecks = append(localLANChecks, fmt.Sprintf(`isInNet(host, "%s", "%s")`, ip4.String(), maskIP.String()))
			}
		}
	}
	localLANExpr := "false"
	if len(localLANChecks) > 0 {
		localLANExpr = strings.Join(localLANChecks, " || ")
	}

	bypassJSON, _ := json.Marshal(bypass)
	domainsJSON, _ := json.Marshal(domains)
	isAll := mode == config.ModeAll
	directFallback := "DIRECT"
	if !r.cfg.DirectPassthrough {
		// 直连透传关闭时，把未命中 WebVPN 的流量也交给本地代理统一阻断，避免直接出校园网
		directFallback = strings.TrimSuffix(proxyTarget, "; DIRECT")
	}

	return fmt.Sprintf(`// Auto-generated by STU-WebVPN (mode=%s)
function matchDomain(host, list) {
    host = host.toLowerCase();
    for (var i = 0; i < list.length; i++) {
        var d = list[i];
        if (host === d || dnsDomainIs(host, "." + d)) {
            return true;
        }
    }
    return false;
}

function FindProxyForURL(url, host) {
    host = host.toLowerCase();
    if (host === "localhost" || host === "127.0.0.1" || host === "::1" || isPlainHostName(host)) {
        return "DIRECT";
    }
    var bypassDomains = %s;
    if (matchDomain(host, bypassDomains)) {
        return "DIRECT";
    }
    if (/^\d+\.\d+\.\d+\.\d+$/.test(host) && (%s)) {
        return "DIRECT";
    }
    if (%v) {
        return "%s";
    }
    if (/^\d+\.\d+\.\d+\.\d+$/.test(host) && (%s)) {
        return "%s";
    }
    var proxyDomains = %s;
    if (matchDomain(host, proxyDomains)) {
        return "%s";
    }
    return "%s";
}
`, mode, string(bypassJSON), localLANExpr, isAll, proxyTarget, ipExpr, proxyTarget, string(domainsJSON), proxyTarget, directFallback)
}
