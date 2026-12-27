package router

import (
	"strings"
	"testing"

	"stu-webvpn4all/internal/config"
)

func TestRouterModes(t *testing.T) {
	// campus 模式
	cfg := config.Default()
	cfg.Mode = config.ModeCampus
	r := New(cfg)
	for _, should := range []string{"www.stu.edu.cn", "oa.stu.edu.cn", "192.168.48.182", "10.54.26.14", "ieeexplore.ieee.org"} {
		if !r.ShouldProxy(should) {
			t.Errorf("campus mode should proxy %q", should)
		}
	}
	for _, bypass := range []string{"www.baidu.com", "webvpn.stu.edu.cn", "www-stu-edu-cn-s.webvpn.stu.edu.cn", "1.1.1.2", "a.stu.edu.cn", "static.geetest.com", "127.0.0.1", "localhost"} {
		if r.ShouldProxy(bypass) {
			t.Errorf("campus mode should bypass %q", bypass)
		}
	}

	// direct 模式
	cfg.Mode = config.ModeDirect
	rDirect := New(cfg)
	for _, host := range []string{"www.stu.edu.cn", "192.168.48.182", "www.bilibili.com"} {
		if rDirect.ShouldProxy(host) {
			t.Errorf("direct mode should never proxy %q", host)
		}
	}
	if !strings.Contains(rDirect.GeneratePAC("127.0.0.1"), `return "DIRECT";`) {
		t.Errorf("direct mode PAC should return DIRECT")
	}

	// all 与兼容 clash 迁移规则
	for _, mode := range []string{config.ModeAll, config.ModeClash} {
		cfg.Mode = mode
		rm := New(cfg)
		if !rm.ShouldProxy("www.bilibili.com") || !rm.ShouldProxy("10.54.26.14") {
			t.Errorf("%s mode should proxy regular sites & private IPs", mode)
		}
		if rm.ShouldProxy("webvpn.stu.edu.cn") || rm.ShouldProxy("1.1.1.2") || rm.ShouldProxy("a.stu.edu.cn") || rm.ShouldProxy("api.geetest.com") {
			t.Errorf("%s mode should still bypass portal/auth/geetest", mode)
		}
	}

	// 直连透传开关关闭时：非 WebVPN 流量应被阻断，核心认证与 WebVPN 门户仍放行
	cfg.Mode = config.ModeCampus
	cfg.DirectPassthrough = false
	rBlock := New(cfg)
	if got := rBlock.Decide("www.baidu.com"); got != RouteBlock {
		t.Errorf("campus mode with DirectPassthrough=false should block external host, got %v", got)
	}
	if got := rBlock.Decide("www.stu.edu.cn"); got != RouteWebVPN {
		t.Errorf("campus mode should still WebVPN stu.edu.cn, got %v", got)
	}
	if got := rBlock.Decide("a.stu.edu.cn"); got != RouteBypass {
		t.Errorf("essential auth domain should always bypass, got %v", got)
	}
	if got := rBlock.DecideDirectRule("www.stu.edu.cn"); got != RouteBlock {
		t.Errorf("non-WebVPN protocol with DirectPassthrough=false should block, got %v", got)
	}

	cfg.DirectPassthrough = true
	rPass := New(cfg)
	if got := rPass.Decide("www.baidu.com"); got != RouteDirect {
		t.Errorf("campus mode with DirectPassthrough=true should direct external host, got %v", got)
	}
	if got := rPass.DecideDirectRule("www.stu.edu.cn"); got != RouteDirect {
		t.Errorf("non-WebVPN protocol with DirectPassthrough=true should passthrough, got %v", got)
	}
}

func TestRouterBypassLocalLAN(t *testing.T) {
	cfg := config.Default()
	cfg.Mode = config.ModeCampus
	cfg.BypassLocalLAN = true

	// 家庭路由器 192.168.1.0/24、手机热点 172.20.10.0/28，同时故意混入过宽的 /8 和 /16 验证掩码保护
	r := NewWithLocalSubnets(cfg, []string{"192.168.1.0/24", "172.20.10.0/28", "10.0.0.0/8", "192.168.0.0/16"})

	if r.ShouldProxy("192.168.1.1") || r.Decide("192.168.1.1") != RouteBypass {
		t.Errorf("local home router 192.168.1.1 should be bypassed")
	}
	if r.ShouldProxy("172.20.10.1") || r.Decide("172.20.10.1") != RouteBypass {
		t.Errorf("local hotspot gateway 172.20.10.1 should be bypassed")
	}
	// 校内私网段（非本机局域网）应继续走 WebVPN，且不能被 /8 或 /16 误吞
	if !r.ShouldProxy("192.168.48.182") || r.Decide("192.168.48.182") != RouteWebVPN {
		t.Errorf("campus private IP 192.168.48.182 should still proxy via WebVPN")
	}
	if !r.ShouldProxy("10.54.26.14") || r.Decide("10.54.26.14") != RouteWebVPN {
		t.Errorf("campus private IP 10.54.26.14 should still proxy via WebVPN")
	}

	// PAC 中应生成本机局域网 DIRECT 规则
	pac := r.GeneratePAC("127.0.0.1")
	if !strings.Contains(pac, `isInNet(host, "192.168.1.0", "255.255.255.0")`) {
		t.Errorf("PAC should contain local LAN direct rule, got:\n%s", pac)
	}

	// 关闭 BypassLocalLAN 后应恢复代理 192.168.1.1
	cfg.BypassLocalLAN = false
	rOff := NewWithLocalSubnets(cfg, []string{"192.168.1.0/24"})
	if !rOff.ShouldProxy("192.168.1.1") {
		t.Errorf("192.168.1.1 should proxy when BypassLocalLAN=false")
	}
}

func TestRouterGeneratePACWithSSO(t *testing.T) {
	cfg := config.Default()
	cfg.Mode = config.ModeDirect
	cfg.DirectPassthrough = true
	cfg.ProxyPort = 18118
	r := New(cfg)

	pac := r.GeneratePACWithSSO("127.0.0.1", []string{"sso.stu.edu.cn"})
	if !strings.Contains(pac, `"sso.stu.edu.cn"`) || !strings.Contains(pac, "PROXY 127.0.0.1:18118; DIRECT") || !strings.Contains(pac, `return "DIRECT";`) {
		t.Fatalf("unexpected direct+SSO PAC:\n%s", pac)
	}
	plain := r.GeneratePAC("127.0.0.1")
	if strings.Contains(plain, "PROXY 127.0.0.1:18118") {
		t.Fatalf("plain direct PAC should not route through proxy:\n%s", plain)
	}
}
