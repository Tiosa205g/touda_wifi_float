//go:build windows

package tun

import (
	"encoding/binary"
	"net/netip"
	"sync/atomic"
	"testing"
	"unsafe"

	"golang.org/x/net/dns/dnsmessage"
	"stu-webvpn4all/internal/config"
)

func buildFakeTLSClientHello(sni string) []byte {
	sniBytes := []byte(sni)
	// server_name extension body
	extBody := make([]byte, 2+1+2+len(sniBytes))
	binary.BigEndian.PutUint16(extBody[0:2], uint16(1+2+len(sniBytes)))
	extBody[2] = 0x00 // host_name
	binary.BigEndian.PutUint16(extBody[3:5], uint16(len(sniBytes)))
	copy(extBody[5:], sniBytes)

	// extension entry
	extEntry := make([]byte, 4+len(extBody))
	binary.BigEndian.PutUint16(extEntry[0:2], 0x0000)
	binary.BigEndian.PutUint16(extEntry[2:4], uint16(len(extBody)))
	copy(extEntry[4:], extBody)

	// ClientHello body: version(2) + random(32) + sidLen(1) + csLen(2) + cs(2) + compLen(1) + comp(1) + extsLen(2) + exts
	var hello []byte
	hello = append(hello, 0x03, 0x03)              // TLS 1.2
	hello = append(hello, make([]byte, 32)...)     // random
	hello = append(hello, 0x00)                    // session id len
	hello = append(hello, 0x00, 0x02, 0x13, 0x01)  // cipher suites
	hello = append(hello, 0x01, 0x00)              // compression
	extsLen := make([]byte, 2)
	binary.BigEndian.PutUint16(extsLen, uint16(len(extEntry)))
	hello = append(hello, extsLen...)
	hello = append(hello, extEntry...)

	// Handshake header
	hs := make([]byte, 4+len(hello))
	hs[0] = 0x01
	hs[1] = byte(len(hello) >> 16)
	hs[2] = byte(len(hello) >> 8)
	hs[3] = byte(len(hello))
	copy(hs[4:], hello)

	// TLS record header
	rec := make([]byte, 5+len(hs))
	rec[0] = 0x16
	rec[1] = 0x03
	rec[2] = 0x01
	binary.BigEndian.PutUint16(rec[3:5], uint16(len(hs)))
	copy(rec[5:], hs)
	return rec
}

func TestSniffTCPProtocol(t *testing.T) {
	hello := buildFakeTLSClientHello("oa.stu.edu.cn")
	isTLS, sni, isHTTP, httpHost := SniffTCPProtocol(hello)
	if !isTLS || sni != "oa.stu.edu.cn" || isHTTP || httpHost != "" {
		t.Fatalf("unexpected TLS sniff result: isTLS=%v sni=%q isHTTP=%v host=%q", isTLS, sni, isHTTP, httpHost)
	}

	httpReq := []byte("GET /index.html HTTP/1.1\r\nHost: lib.stu.edu.cn:8080\r\n\r\n")
	isTLS, sni, isHTTP, httpHost = SniffTCPProtocol(httpReq)
	if isTLS || !isHTTP || httpHost != "lib.stu.edu.cn" {
		t.Fatalf("unexpected HTTP sniff result: isTLS=%v sni=%q isHTTP=%v host=%q", isTLS, sni, isHTTP, httpHost)
	}

	sshBanner := []byte("SSH-2.0-OpenSSH_9.6\r\n")
	isTLS, sni, isHTTP, httpHost = SniffTCPProtocol(sshBanner)
	if isTLS || isHTTP {
		t.Fatalf("SSH should not be detected as TLS/HTTP: isTLS=%v isHTTP=%v", isTLS, isHTTP)
	}
}

func buildDNSQueryPacket(domain string, qtype dnsmessage.Type) []byte {
	name := dnsmessage.MustNewName(domain + ".")
	msg := dnsmessage.Message{
		Header: dnsmessage.Header{ID: 0x1234, RecursionDesired: true},
		Questions: []dnsmessage.Question{{
			Name:  name,
			Type:  qtype,
			Class: dnsmessage.ClassINET,
		}},
	}
	b, _ := msg.Pack()
	return b
}

func TestFakeIPAndDNSHandler(t *testing.T) {
	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = false
	})

	pool := NewFakeIPPool()
	var blocked atomic.Int64
	h := NewDNSHandler(store, pool, nil, nil, nil, func() { blocked.Add(1) })

	// 1. 校内域名 -> 返回 FakeIPv4
	respRaw, err := h.HandlePacket(buildDNSQueryPacket("oa.stu.edu.cn", dnsmessage.TypeA))
	if err != nil {
		t.Fatalf("HandlePacket campus A failed: %v", err)
	}
	var p dnsmessage.Parser
	if _, err := p.Start(respRaw); err != nil {
		t.Fatalf("parse dns response: %v", err)
	}
	_ = p.SkipAllQuestions()
	ans, err := p.AllAnswers()
	if err != nil || len(ans) != 1 {
		t.Fatalf("expected 1 FakeIP answer, got %d (err=%v)", len(ans), err)
	}
	ar := ans[0].Body.(*dnsmessage.AResource)
	ip := netip.AddrFrom4(ar.A)
	if !IsFakeIP(ip) {
		t.Fatalf("expected FakeIP in 198.19/16, got %s", ip)
	}
	if gotDomain, ok := pool.Lookup(ip); !ok || gotDomain != "oa.stu.edu.cn" {
		t.Fatalf("FakeIP reverse lookup mismatch: ok=%v domain=%q", ok, gotDomain)
	}

	// 2. 校内域名 AAAA -> 返回空成功响应 (防 IPv6 旁路)
	resp6, err := h.HandlePacket(buildDNSQueryPacket("oa.stu.edu.cn", dnsmessage.TypeAAAA))
	if err != nil {
		t.Fatalf("HandlePacket campus AAAA failed: %v", err)
	}
	var p6 dnsmessage.Parser
	hdr6, _ := p6.Start(resp6)
	_ = p6.SkipAllQuestions()
	ans6, _ := p6.AllAnswers()
	if hdr6.RCode != dnsmessage.RCodeSuccess || len(ans6) != 0 {
		t.Fatalf("expected NOERROR empty AAAA for FakeIP domain, got rcode=%v len=%d", hdr6.RCode, len(ans6))
	}

	// 3. 校外域名且 DirectPassthrough=false -> 返回 REFUSED 并计入阻断
	respExt, err := h.HandlePacket(buildDNSQueryPacket("www.baidu.com", dnsmessage.TypeA))
	if err != nil {
		t.Fatalf("HandlePacket external blocked failed: %v", err)
	}
	var pExt dnsmessage.Parser
	hdrExt, _ := pExt.Start(respExt)
	if hdrExt.RCode != dnsmessage.RCodeRefused || blocked.Load() != 1 {
		t.Fatalf("expected RCodeRefused & blocked=1, got rcode=%v blocked=%d", hdrExt.RCode, blocked.Load())
	}

	// 4. a.stu.edu.cn 即使关闭直连透传也始终返回 1.1.1.2
	respAuth, err := h.HandlePacket(buildDNSQueryPacket("a.stu.edu.cn", dnsmessage.TypeA))
	if err != nil {
		t.Fatalf("HandlePacket a.stu.edu.cn failed: %v", err)
	}
	var pAuth dnsmessage.Parser
	_, _ = pAuth.Start(respAuth)
	_ = pAuth.SkipAllQuestions()
	ansAuth, _ := pAuth.AllAnswers()
	if len(ansAuth) != 1 || netip.AddrFrom4(ansAuth[0].Body.(*dnsmessage.AResource).A).String() != "1.1.1.2" {
		t.Fatalf("expected 1.1.1.2 for a.stu.edu.cn")
	}
}

func TestNICClassificationAndStructSizes(t *testing.T) {
	// 验证 Windows amd64 MIB 结构体尺寸与 iphlpapi ABI 一致
	if sz := unsafe.Sizeof(mibUnicastIPAddressRow{}); sz != 80 {
		t.Fatalf("unexpected mibUnicastIPAddressRow size: got %d, want 80", sz)
	}
	if sz := unsafe.Sizeof(mibIPforwardRow2{}); sz != 104 {
		t.Fatalf("unexpected mibIPforwardRow2 size: got %d, want 104", sz)
	}
	if sz := unsafe.Sizeof(dnsInterfaceSettings{}); sz != 64 {
		t.Fatalf("unexpected dnsInterfaceSettings size: got %d, want 64", sz)
	}

	cases := []struct {
		name, desc string
		ifType     uint32
		split      bool
		want       string
	}{
		{"STU-WebVPN", "Wintun Userspace Tunnel", ifTypePropVirtual, true, "our_tun"},
		{"Meta", "Wintun Userspace Tunnel", ifTypePropVirtual, true, "clash_tun"},
		{"Clash", "Clash Tunnel", ifTypeEthernetCSMACD, true, "clash_tun"},
		{"Tailscale", "Tailscale Tunnel", ifTypePropVirtual, false, "virtual"},
		{"VMware Network Adapter VMnet8", "VMware Virtual Ethernet Adapter", ifTypeEthernetCSMACD, false, "virtual"},
		{"vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", ifTypeEthernetCSMACD, false, "virtual"},
		{"WLAN", "Intel(R) Wi-Fi 6E AX211 160MHz", ifTypeIEEE80211, false, "physical"},
		{"以太网", "Realtek PCIe GbE Family Controller", ifTypeEthernetCSMACD, false, "physical"},
	}
	for _, tc := range cases {
		if got := classifyAdapter(tc.name, tc.desc, tc.ifType, "STU-WebVPN", tc.split); got != tc.want {
			t.Errorf("classifyAdapter(%q, %q) = %q, want %q", tc.name, tc.desc, got, tc.want)
		}
	}

	// 在当前宿主机运行真实网卡枚举（确保无越界/崩溃）
	snap := DiscoverNetworkState("STU-WebVPN")
	_ = snap
}
