//go:build windows

package tun

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/netip"
	"sync/atomic"
	"testing"
	"time"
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

	// 2. 校内域名 AAAA -> 返回空成功响应 + SOA (防 IPv6 旁路并支持负缓存)
	resp6, err := h.HandlePacket(buildDNSQueryPacket("oa.stu.edu.cn", dnsmessage.TypeAAAA))
	if err != nil {
		t.Fatalf("HandlePacket campus AAAA failed: %v", err)
	}
	var p6 dnsmessage.Parser
	hdr6, _ := p6.Start(resp6)
	_ = p6.SkipAllQuestions()
	ans6, _ := p6.AllAnswers()
	auth6, _ := p6.AllAuthorities()
	if hdr6.RCode != dnsmessage.RCodeSuccess || len(ans6) != 0 || len(auth6) != 1 || auth6[0].Header.Type != dnsmessage.TypeSOA {
		t.Fatalf("expected NOERROR empty AAAA with SOA for FakeIP domain, got rcode=%v ans=%d auth=%d", hdr6.RCode, len(ans6), len(auth6))
	}

	// 3. 校外域名且 DirectPassthrough=false -> 返回 NXDOMAIN + SOA 并计入阻断（防 REFUSED 诱发 Windows 多网卡回退）
	respExt, err := h.HandlePacket(buildDNSQueryPacket("www.baidu.com", dnsmessage.TypeA))
	if err != nil {
		t.Fatalf("HandlePacket external blocked failed: %v", err)
	}
	var pExt dnsmessage.Parser
	hdrExt, _ := pExt.Start(respExt)
	_ = pExt.SkipAllQuestions()
	_ = pExt.SkipAllAnswers()
	authExt, _ := pExt.AllAuthorities()
	if hdrExt.RCode != dnsmessage.RCodeNameError || blocked.Load() != 1 || len(authExt) != 1 || authExt[0].Header.Type != dnsmessage.TypeSOA {
		t.Fatalf("expected NXDOMAIN with SOA & blocked=1, got rcode=%v blocked=%d auth=%d", hdrExt.RCode, blocked.Load(), len(authExt))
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
		{"宽带连接", "WAN Miniport (PPPOE)", ifTypePPP, false, "physical"},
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

func TestFakeIPPoolSkipsZeroAnd255(t *testing.T) {
	pool := NewFakeIPPool()
	for i := 0; i < 650; i++ {
		ip := pool.Allocate(fmt.Sprintf("host-%d.stu.edu.cn", i))
		if !IsFakeIP(ip) {
			t.Fatalf("allocated non-FakeIP: %s", ip)
		}
		b := ip.As4()
		if b[3] == 0 || b[3] == 255 {
			t.Fatalf("FakeIPPool allocated forbidden boundary address: %s", ip)
		}
	}
}

func TestDNSHandlerRulesPTRCanaryAndAutoBypass(t *testing.T) {
	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = false
		c.BypassLocalLAN = false
	})

	pool := NewFakeIPPool()
	var upstreamHits atomic.Int64
	var logCount atomic.Int64
	var bypassTarget atomic.Value
	bypassTarget.Store("")

	h := NewDNSHandler(
		store,
		pool,
		func() []string { return []string{"127.0.0.1:53"} },
		func(ctx context.Context, network, addr string) (net.Conn, error) {
			upstreamHits.Add(1)
			return nil, fmt.Errorf("upstream should not be called in this test")
		},
		func(tag, level, format string, args ...any) {
			if tag == "BLOCK" {
				logCount.Add(1)
			}
		},
		nil,
	)
	h.SetAutoBypassChecker(func(host string) bool {
		v, _ := bypassTarget.Load().(string)
		return v != "" && host == v
	})

	// 1. SVCB / HTTPS / CNAME / TXT 在关闭直连时均不泄漏到上游
	for _, qt := range []dnsmessage.Type{dnsTypeSVCB, dnsTypeHTTPS, dnsmessage.TypeCNAME, dnsmessage.TypeTXT} {
		resp, err := h.HandlePacket(buildDNSQueryPacket("oa.stu.edu.cn", qt))
		if err != nil {
			t.Fatalf("query type %v failed: %v", qt, err)
		}
		var p dnsmessage.Parser
		hdr, _ := p.Start(resp)
		if hdr.RCode != dnsmessage.RCodeSuccess {
			t.Fatalf("expected NOERROR for %v on WebVPN domain, got %v", qt, hdr.RCode)
		}
	}
	if upstreamHits.Load() != 0 {
		t.Fatalf("expected 0 upstream hits for campus non-A queries, got %d", upstreamHits.Load())
	}

	// 2. PTR 反向查询 FakeIP：命中返回域名，未命中返回 NXDOMAIN，均不外泄
	fakeIP := pool.Allocate("lib.stu.edu.cn")
	b := fakeIP.As4()
	ptrHit := fmt.Sprintf("%d.%d.%d.%d.in-addr.arpa", b[3], b[2], b[1], b[0])
	respPTR, err := h.HandlePacket(buildDNSQueryPacket(ptrHit, dnsmessage.TypePTR))
	if err != nil {
		t.Fatalf("PTR hit query failed: %v", err)
	}
	var pPTR dnsmessage.Parser
	_, _ = pPTR.Start(respPTR)
	_ = pPTR.SkipAllQuestions()
	ansPTR, _ := pPTR.AllAnswers()
	if len(ansPTR) != 1 || ansPTR[0].Body.(*dnsmessage.PTRResource).PTR.String() != "lib.stu.edu.cn." {
		t.Fatalf("unexpected PTR hit answer: %+v", ansPTR)
	}
	respPTRMiss, _ := h.HandlePacket(buildDNSQueryPacket("99.9.19.198.in-addr.arpa", dnsmessage.TypePTR))
	var pPTRMiss dnsmessage.Parser
	hdrMiss, _ := pPTRMiss.Start(respPTRMiss)
	if hdrMiss.RCode != dnsmessage.RCodeNameError {
		t.Fatalf("expected NXDOMAIN for unmapped FakeIP PTR, got %v", hdrMiss.RCode)
	}

	// 3. DoH 哨兵域名返回 NXDOMAIN；localhost 返回 127.0.0.1 / ::1
	for _, canary := range []string{"use-application-dns.net", "mask.icloud.com", "mask-h2.icloud.com"} {
		resp, err := h.HandlePacket(buildDNSQueryPacket(canary, dnsmessage.TypeA))
		if err != nil {
			t.Fatalf("canary %s failed: %v", canary, err)
		}
		var pc dnsmessage.Parser
		hdrc, _ := pc.Start(resp)
		if hdrc.RCode != dnsmessage.RCodeNameError {
			t.Fatalf("expected NXDOMAIN for canary %s, got %v", canary, hdrc.RCode)
		}
	}
	respLH4, _ := h.HandlePacket(buildDNSQueryPacket("localhost", dnsmessage.TypeA))
	var pl4 dnsmessage.Parser
	_, _ = pl4.Start(respLH4)
	_ = pl4.SkipAllQuestions()
	ansLH4, _ := pl4.AllAnswers()
	if len(ansLH4) != 1 || netip.AddrFrom4(ansLH4[0].Body.(*dnsmessage.AResource).A).String() != "127.0.0.1" {
		t.Fatalf("expected 127.0.0.1 for localhost A")
	}
	respLH6, _ := h.HandlePacket(buildDNSQueryPacket("app.localhost", dnsmessage.TypeAAAA))
	var pl6 dnsmessage.Parser
	_, _ = pl6.Start(respLH6)
	_ = pl6.SkipAllQuestions()
	ansLH6, _ := pl6.AllAnswers()
	if len(ansLH6) != 1 || netip.AddrFrom16(ansLH6[0].Body.(*dnsmessage.AAAAResource).AAAA).String() != "::1" {
		t.Fatalf("expected ::1 for app.localhost AAAA")
	}

	// 4. 忽略 Response=true 数据包
	if _, err := h.HandlePacket(respLH4); err == nil {
		t.Fatalf("expected HandlePacket to ignore DNS response packet")
	}

	// 5. 阻断日志限流（连续阻断同一域名只记录 1 次）
	for i := 0; i < 5; i++ {
		_, _ = h.HandlePacket(buildDNSQueryPacket("blocked.example.com", dnsmessage.TypeA))
	}
	if logCount.Load() != 1 {
		t.Fatalf("expected block log to be rate-limited to 1, got %d", logCount.Load())
	}

	// 6. ModeAll 下 FakeIP 排除列表与自动旁路
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.DirectPassthrough = false
	})
	respNCSI, _ := h.HandlePacket(buildDNSQueryPacket("dns.msftncsi.com", dnsmessage.TypeA))
	var pNCSI dnsmessage.Parser
	_, _ = pNCSI.Start(respNCSI)
	_ = pNCSI.SkipAllQuestions()
	ansNCSI, _ := pNCSI.AllAnswers()
	if len(ansNCSI) != 1 || netip.AddrFrom4(ansNCSI[0].Body.(*dnsmessage.AResource).A).String() != "131.107.255.255" {
		t.Fatalf("expected NCSI static IP 131.107.255.255 when DirectPassthrough=false")
	}

	_ = store.Update(func(c *config.Config) {
		c.DirectPassthrough = true
		c.BypassLocalLAN = true
	})
	before := upstreamHits.Load()
	for _, host := range []string{"dns.msftncsi.com", "localhost.ptlogin2.qq.com", "printer.local", "myhost", "stun.l.google.com"} {
		_, _ = h.HandlePacket(buildDNSQueryPacket(host, dnsmessage.TypeA))
	}
	if upstreamHits.Load()-before != 5 {
		t.Fatalf("expected all 5 FakeIP-excluded hosts to bypass to upstream, got %d", upstreamHits.Load()-before)
	}

	// 自动旁路域名在 DirectPassthrough=true 时不再返回 FakeIP
	bypassTarget.Store("pinned.example.com")
	before = upstreamHits.Load()
	_, _ = h.HandlePacket(buildDNSQueryPacket("pinned.example.com", dnsmessage.TypeA))
	if upstreamHits.Load()-before != 1 {
		t.Fatalf("expected auto-bypassed host to query upstream instead of FakeIP")
	}

	// 在 DirectPassthrough=false 时自动旁路域名走阻断而非 FakeIP
	_ = store.Update(func(c *config.Config) {
		c.DirectPassthrough = false
	})
	respBP, _ := h.HandlePacket(buildDNSQueryPacket("pinned.example.com", dnsmessage.TypeA))
	var pBP dnsmessage.Parser
	hdrBP, _ := pBP.Start(respBP)
	if hdrBP.RCode != dnsmessage.RCodeNameError {
		t.Fatalf("expected NXDOMAIN for auto-bypassed host when DirectPassthrough=false, got %v", hdrBP.RCode)
	}
}

func startMockUDPDNSServer(t *testing.T, handler func(query []byte) []byte) (string, func()) {
	t.Helper()
	pc, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen mock udp dns: %v", err)
	}
	go func() {
		buf := make([]byte, 4096)
		for {
			n, addr, err := pc.ReadFrom(buf)
			if err != nil {
				return
			}
			if resp := handler(buf[:n]); len(resp) > 0 {
				_, _ = pc.WriteTo(resp, addr)
			}
		}
	}()
	return pc.LocalAddr().String(), func() { _ = pc.Close() }
}

func startMockTCPDNSServer(t *testing.T, handler func(query []byte) []byte) (string, func()) {
	t.Helper()
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen mock tcp dns: %v", err)
	}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				var lenBuf [2]byte
				if _, err := io.ReadFull(conn, lenBuf[:]); err != nil {
					return
				}
				qLen := int(binary.BigEndian.Uint16(lenBuf[:]))
				q := make([]byte, qLen)
				if _, err := io.ReadFull(conn, q); err != nil {
					return
				}
				resp := handler(q)
				if len(resp) == 0 {
					return
				}
				binary.BigEndian.PutUint16(lenBuf[:], uint16(len(resp)))
				_, _ = conn.Write(append(lenBuf[:], resp...))
			}(c)
		}
	}()
	return ln.Addr().String(), func() { _ = ln.Close() }
}

func TestDNSUpstreamFailoverTTLAndTC(t *testing.T) {
	// Server 1: 黑洞（静默丢包）
	blackholeAddr, closeBH := startMockUDPDNSServer(t, func(query []byte) []byte { return nil })
	defer closeBH()

	// Server 2: 返回 SERVFAIL
	servfailAddr, closeSF := startMockUDPDNSServer(t, func(query []byte) []byte {
		var p dnsmessage.Parser
		hdr, _ := p.Start(query)
		q, _ := p.Question()
		resp, _ := buildDNSError(hdr, q, dnsmessage.RCodeServerFailure)
		return resp
	})
	defer closeSF()

	// Server 3: 正常应答（含污染 IP 过滤与 IPv6-only 回退）
	goodAddr, closeGood := startMockUDPDNSServer(t, func(query []byte) []byte {
		var p dnsmessage.Parser
		hdr, _ := p.Start(query)
		q, _ := p.Question()
		name := q.Name.String()
		switch {
		case name == "poisoned.example.com." && q.Type == dnsmessage.TypeA:
			b := dnsmessage.NewBuilder(nil, dnsmessage.Header{ID: hdr.ID, Response: true, RCode: dnsmessage.RCodeSuccess})
			_ = b.StartQuestions()
			_ = b.Question(q)
			_ = b.StartAnswers()
			_ = b.AResource(dnsmessage.ResourceHeader{Name: q.Name, Type: dnsmessage.TypeA, Class: dnsmessage.ClassINET, TTL: 2}, dnsmessage.AResource{A: [4]byte{198, 18, 0, 5}})
			_ = b.AResource(dnsmessage.ResourceHeader{Name: q.Name, Type: dnsmessage.TypeA, Class: dnsmessage.ClassINET, TTL: 20}, dnsmessage.AResource{A: [4]byte{1, 2, 3, 4}})
			out, _ := b.Finish()
			return out
		case name == "v6only.example.com." && q.Type == dnsmessage.TypeA:
			out, _ := buildDNSEmptySuccessWithSOA(hdr, q, 10)
			return out
		case name == "v6only.example.com." && q.Type == dnsmessage.TypeAAAA:
			out, _ := buildDNSAAAAResponse(hdr, q, [][16]byte{netip.MustParseAddr("2001:db8::10").As16()}, 30)
			return out
		default:
			out, _ := buildDNSAResponse(hdr, q, [][4]byte{{93, 184, 216, 34}}, 15)
			return out
		}
	})
	defer closeGood()

	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = true
	})

	h := NewDNSHandler(
		store,
		NewFakeIPPool(),
		func() []string { return []string{blackholeAddr, servfailAddr, goodAddr} },
		nil,
		nil,
		nil,
	)
	h.perServerTimeout = 150 * time.Millisecond

	// 1. 故障转移 + 污染 IP (198.18.0.5) 过滤 + 真实 TTL 缓存 + IP->域名反查
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	ip, err := h.ResolveRealIPv4(ctx, "poisoned.example.com")
	if err != nil || ip.String() != "1.2.3.4" {
		t.Fatalf("expected failover & poison filter to yield 1.2.3.4, got %s (err=%v)", ip, err)
	}
	if d, ok := h.LookupResolvedDomain(ip); !ok || d != "poisoned.example.com" {
		t.Fatalf("expected reverse domain lookup hit for %s, got ok=%v domain=%q", ip, ok, d)
	}
	h.ClearCache()
	if _, ok := h.LookupResolvedDomain(ip); ok {
		t.Fatalf("expected cache cleared after ClearCache()")
	}

	// 2. 纯 IPv6 回退 + 拒绝 FakeIP 字面量
	ip6, err := h.ResolveRealIP(ctx, "tcp", "v6only.example.com")
	if err != nil || ip6.String() != "2001:db8::10" {
		t.Fatalf("expected IPv6 fallback 2001:db8::10, got %s (err=%v)", ip6, err)
	}
	if _, err := h.ResolveRealIP(ctx, "tcp", "198.19.0.10"); err == nil {
		t.Fatalf("expected ResolveRealIP to reject FakeIP literal")
	}

	// 3. TC=1 超大响应：UDP 客户端保留 TC=1，TCP 客户端拿到完整响应
	buildLargeResp := func(query []byte) []byte {
		var p dnsmessage.Parser
		hdr, _ := p.Start(query)
		q, _ := p.Question()
		b := dnsmessage.NewBuilder(nil, dnsmessage.Header{ID: hdr.ID, Response: true, RCode: dnsmessage.RCodeSuccess})
		_ = b.StartQuestions()
		_ = b.Question(q)
		_ = b.StartAnswers()
		for i := 0; i < 40; i++ {
			_ = b.AResource(dnsmessage.ResourceHeader{Name: q.Name, Type: dnsmessage.TypeA, Class: dnsmessage.ClassINET, TTL: 30}, dnsmessage.AResource{A: [4]byte{10, 0, 0, byte(i + 1)}})
		}
		out, _ := b.Finish()
		return out
	}
	tcUDPAddr, closeTCUDP := startMockUDPDNSServer(t, func(query []byte) []byte {
		var p dnsmessage.Parser
		hdr, _ := p.Start(query)
		q, _ := p.Question()
		out, _ := buildDNSError(hdr, q, dnsmessage.RCodeSuccess)
		out[2] |= 0x02 // TC bit
		return out
	})
	defer closeTCUDP()
	tcTCPAddr, closeTCTCP := startMockTCPDNSServer(t, buildLargeResp)
	defer closeTCTCP()
	_, tcpPort, _ := net.SplitHostPort(tcTCPAddr)
	tcCombined := tcUDPAddr
	_ = tcpPort

	// 使用自定义 dialer 将同地址 UDP/TCP 路由至各自 mock 端口
	hTC := NewDNSHandler(
		store,
		NewFakeIPPool(),
		func() []string { return []string{tcCombined} },
		func(ctx context.Context, network, addr string) (net.Conn, error) {
			d := &net.Dialer{Timeout: time.Second}
			if network == "tcp4" {
				return d.DialContext(ctx, "tcp4", tcTCPAddr)
			}
			return d.DialContext(ctx, "udp4", tcUDPAddr)
		},
		nil,
		nil,
	)
	udpResp, err := hTC.HandlePacketProto(buildDNSQueryPacket("big.example.com", dnsmessage.TypeA), false)
	if err != nil {
		t.Fatalf("UDP TC query failed: %v", err)
	}
	if len(udpResp) < 12 || udpResp[2]&0x02 == 0 {
		t.Fatalf("expected UDP client to receive truncated TC=1 response when TCP answer exceeds UDP size")
	}
	tcpResp, err := hTC.HandlePacketProto(buildDNSQueryPacket("big.example.com", dnsmessage.TypeA), true)
	if err != nil {
		t.Fatalf("TCP TC query failed: %v", err)
	}
	if len(tcpResp) <= 512 || tcpResp[2]&0x02 != 0 {
		t.Fatalf("expected TCP client to receive full untruncated response, got len=%d", len(tcpResp))
	}
}

func TestDirectDialContextFailClosed(t *testing.T) {
	store := config.NewStore(t.TempDir())
	m := NewManager(store, nil, nil, nil, nil)

	// 1. 直接拒绝 FakeIP 与 Clash FakeIP 保留网段
	ctx := context.Background()
	if _, err := m.DirectDialContext(ctx, "tcp", "198.19.0.10:443"); err == nil {
		t.Fatalf("expected DirectDialContext to reject 198.19.0.10")
	}
	if _, err := m.DirectDialContext(ctx, "tcp", "198.18.0.5:443"); err == nil {
		t.Fatalf("expected DirectDialContext to reject 198.18.0.5")
	}

	// 2. TUN 运行中且缓存物理出口网卡为空时：DirectDialContext 必须先即时刷新；
	//    若刷新后仍无可用物理网卡则 fail-closed 拒绝未绑定拨号（防止 DNS 自环风暴）。
	m.mu.Lock()
	m.running = true
	m.mu.Unlock()
	m.netMu.Lock()
	m.netSnap = NetworkSnapshot{}
	m.netMu.Unlock()
	conn, err := m.DirectDialContext(ctx, "udp4", "223.5.5.5:53")
	if conn != nil {
		_ = conn.Close()
	}
	if m.NetworkSnapshot().PrimaryPhys == nil {
		if err == nil {
			t.Fatalf("expected fail-closed error when TUN is running without physical NIC")
		}
	} else if err != nil {
		t.Fatalf("expected DirectDialContext to succeed after refreshing live physical NIC %s, got: %v", m.NetworkSnapshot().PrimaryPhys.Name, err)
	}
}
