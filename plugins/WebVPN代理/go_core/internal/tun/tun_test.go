//go:build windows

package tun

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/netip"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unsafe"

	"github.com/metacubex/gvisor/pkg/buffer"
	"github.com/metacubex/gvisor/pkg/tcpip"
	"github.com/metacubex/gvisor/pkg/tcpip/checksum"
	"github.com/metacubex/gvisor/pkg/tcpip/header"
	"github.com/metacubex/gvisor/pkg/tcpip/link/channel"
	"github.com/metacubex/gvisor/pkg/tcpip/network/ipv4"
	"github.com/metacubex/gvisor/pkg/tcpip/network/ipv6"
	"github.com/metacubex/gvisor/pkg/tcpip/stack"
	"github.com/metacubex/gvisor/pkg/tcpip/transport/udp"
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
	if sz := unsafe.Sizeof(mibIPInterfaceRow{}); sz != 176 {
		t.Fatalf("unexpected mibIPInterfaceRow size: got %d, want 176", sz)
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

func TestShouldFlushRouteRowSkipsLoopback(t *testing.T) {
	const luid = uint64(0x123456)
	if !shouldFlushRouteRow(mibIPforwardRow2{InterfaceLUID: luid, Loopback: false}, luid) {
		t.Fatalf("expected non-loopback route on matching LUID to be flushed")
	}
	if shouldFlushRouteRow(mibIPforwardRow2{InterfaceLUID: luid, Loopback: true}, luid) {
		t.Fatalf("expected loopback route on matching LUID to be preserved")
	}
	if shouldFlushRouteRow(mibIPforwardRow2{InterfaceLUID: luid + 1, Loopback: false}, luid) {
		t.Fatalf("expected route on different LUID to be preserved")
	}
}

func TestIsBetterPrimaryPhysPPPoE(t *testing.T) {
	ethDefault := &NICInfo{Name: "以太网", IfType: ifTypeEthernetCSMACD, HasDefaultV4: true, DefaultMetric: 25, Metric: 25}
	pppDefault := &NICInfo{Name: "宽带连接", IfType: ifTypePPP, HasDefaultV4: true, DefaultMetric: 25, Metric: 25}
	ethBetter := &NICInfo{Name: "以太网2", IfType: ifTypeEthernetCSMACD, HasDefaultV4: true, DefaultMetric: 10, Metric: 10}
	noDefault := &NICInfo{Name: "备用", IfType: ifTypePPP, HasDefaultV4: false, Metric: 5}

	if !isBetterPrimaryPhys(pppDefault, ethDefault) {
		t.Fatalf("expected PPPoE to beat Ethernet when DefaultMetric ties")
	}
	if isBetterPrimaryPhys(ethDefault, pppDefault) {
		t.Fatalf("expected Ethernet not to displace PPPoE when DefaultMetric ties")
	}
	if !isBetterPrimaryPhys(ethBetter, pppDefault) {
		t.Fatalf("expected strictly lower DefaultMetric to win over PPPoE")
	}
	if !isBetterPrimaryPhys(ethDefault, noDefault) {
		t.Fatalf("expected HasDefaultV4 NIC to beat non-default NIC")
	}
	if isBetterPrimaryPhys(noDefault, ethDefault) {
		t.Fatalf("expected non-default NIC not to beat HasDefaultV4 NIC")
	}
}

func TestDNSHandlerIPv6TunReversePTR(t *testing.T) {
	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = true
	})

	var upstreamHits atomic.Int64
	h := NewDNSHandler(
		store,
		NewFakeIPPool(),
		func() []string { return []string{"127.0.0.1:53"} },
		func(ctx context.Context, network, addr string) (net.Conn, error) {
			upstreamHits.Add(1)
			return nil, fmt.Errorf("upstream must not be called for TUN IPv6 PTR")
		},
		nil,
		nil,
	)

	ptr6 := "2.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.8.1.1.8.9.1.d.f.ip6.arpa"
	respRaw, err := h.HandlePacket(buildDNSQueryPacket(ptr6, dnsmessage.TypePTR))
	if err != nil {
		t.Fatalf("IPv6 TUN PTR query failed: %v", err)
	}
	var p dnsmessage.Parser
	hdr, err := p.Start(respRaw)
	if err != nil {
		t.Fatalf("parse IPv6 TUN PTR response: %v", err)
	}
	_ = p.SkipAllQuestions()
	_ = p.SkipAllAnswers()
	auth, _ := p.AllAuthorities()
	if hdr.RCode != dnsmessage.RCodeNameError || len(auth) != 1 || auth[0].Header.Type != dnsmessage.TypeSOA {
		t.Fatalf("expected NXDOMAIN with SOA for IPv6 TUN PTR, got rcode=%v auth=%d", hdr.RCode, len(auth))
	}
	if upstreamHits.Load() != 0 {
		t.Fatalf("expected 0 upstream hits for IPv6 TUN PTR, got %d", upstreamHits.Load())
	}
}

type mockDNSTimeoutErr struct{}

func (mockDNSTimeoutErr) Error() string   { return "i/o timeout" }
func (mockDNSTimeoutErr) Timeout() bool   { return true }
func (mockDNSTimeoutErr) Temporary() bool { return true }

type mockPacketConn struct {
	inCh   chan []byte
	outCh  chan []byte
	done   chan struct{}
	once   sync.Once
	mu     sync.Mutex
	readDL time.Time
}

func newMockPacketConn() *mockPacketConn {
	return &mockPacketConn{
		inCh:  make(chan []byte, 8),
		outCh: make(chan []byte, 8),
		done:  make(chan struct{}),
	}
}

func (c *mockPacketConn) Read(b []byte) (int, error) {
	c.mu.Lock()
	dl := c.readDL
	c.mu.Unlock()
	var timer *time.Timer
	var tch <-chan time.Time
	if !dl.IsZero() {
		d := time.Until(dl)
		if d <= 0 {
			return 0, mockDNSTimeoutErr{}
		}
		timer = time.NewTimer(d)
		defer timer.Stop()
		tch = timer.C
	}
	select {
	case pkt := <-c.inCh:
		return copy(b, pkt), nil
	case <-tch:
		return 0, mockDNSTimeoutErr{}
	case <-c.done:
		return 0, io.EOF
	}
}

func (c *mockPacketConn) Write(b []byte) (int, error) {
	cp := make([]byte, len(b))
	copy(cp, b)
	select {
	case c.outCh <- cp:
		return len(b), nil
	case <-c.done:
		return 0, io.ErrClosedPipe
	}
}

func (c *mockPacketConn) Close() error {
	c.once.Do(func() { close(c.done) })
	return nil
}

func (c *mockPacketConn) LocalAddr() net.Addr                { return &net.UDPAddr{IP: net.IPv4(198, 19, 254, 2), Port: 53} }
func (c *mockPacketConn) RemoteAddr() net.Addr               { return &net.UDPAddr{IP: net.IPv4(198, 19, 254, 1), Port: 54321} }
func (c *mockPacketConn) SetDeadline(t time.Time) error      { return c.SetReadDeadline(t) }
func (c *mockPacketConn) SetReadDeadline(t time.Time) error  { c.mu.Lock(); c.readDL = t; c.mu.Unlock(); return nil }
func (c *mockPacketConn) SetWriteDeadline(t time.Time) error { return nil }

func TestHandleUDPDNSNoDropDuringSlowUpstream(t *testing.T) {
	slowAddr, closeSlow := startMockUDPDNSServer(t, func(query []byte) []byte {
		time.Sleep(600 * time.Millisecond)
		var p dnsmessage.Parser
		hdr, _ := p.Start(query)
		q, _ := p.Question()
		out, _ := buildDNSNegativeResponse(hdr, q, dnsmessage.RCodeNameError, 5)
		return out
	})
	defer closeSlow()

	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = true
	})

	m := NewManager(store, nil, nil, nil, nil)
	m.dnsHandler = NewDNSHandler(
		store,
		m.fakePool,
		func() []string { return []string{slowAddr} },
		nil,
		nil,
		nil,
	)

	conn := newMockPacketConn()
	exited := make(chan struct{})
	go func() {
		defer close(exited)
		m.handleUDPDNS(conn)
	}()

	buildQueryWithID := func(id uint16, domain string, qtype dnsmessage.Type) []byte {
		msg := dnsmessage.Message{
			Header: dnsmessage.Header{ID: id, RecursionDesired: true},
			Questions: []dnsmessage.Question{{
				Name:  dnsmessage.MustNewName(domain + "."),
				Type:  qtype,
				Class: dnsmessage.ClassINET,
			}},
		}
		b, _ := msg.Pack()
		return b
	}

	// Query 1: 慢上游 PTR
	conn.inCh <- buildQueryWithID(0x1001, "8.8.8.8.in-addr.arpa", dnsmessage.TypePTR)
	time.Sleep(80 * time.Millisecond)

	// Query 2: 在 Query 1 仍在途时通过同一 UDP 连接发送 oa.stu.edu.cn A
	q2Sent := time.Now()
	conn.inCh <- buildQueryWithID(0x1002, "oa.stu.edu.cn", dnsmessage.TypeA)

	gotQ1 := false
	gotQ2 := false
	deadline := time.After(3 * time.Second)
	for !(gotQ1 && gotQ2) {
		select {
		case resp := <-conn.outCh:
			var p dnsmessage.Parser
			hdr, err := p.Start(resp)
			if err != nil {
				t.Fatalf("parse dns response: %v", err)
			}
			switch hdr.ID {
			case 0x1002:
				if elapsed := time.Since(q2Sent); elapsed > 400*time.Millisecond {
					t.Fatalf("expected FakeIP query to reply promptly without head-of-line blocking, took %v", elapsed)
				}
				_ = p.SkipAllQuestions()
				ans, err := p.AllAnswers()
				if err != nil || len(ans) != 1 || !IsFakeIP(netip.AddrFrom4(ans[0].Body.(*dnsmessage.AResource).A)) {
					t.Fatalf("expected FakeIP A record for oa.stu.edu.cn, got %d answers (err=%v)", len(ans), err)
				}
				gotQ2 = true
			case 0x1001:
				if hdr.RCode != dnsmessage.RCodeNameError {
					t.Fatalf("expected NXDOMAIN for slow PTR query, got %v", hdr.RCode)
				}
				gotQ1 = true
			default:
				t.Fatalf("unexpected DNS txID: 0x%x", hdr.ID)
			}
		case <-deadline:
			t.Fatalf("timed out waiting for responses (gotQ1=%v gotQ2=%v)", gotQ1, gotQ2)
		}
	}

	// 空闲后应自动退出
	select {
	case <-exited:
	case <-time.After(7 * time.Second):
		_ = conn.Close()
		t.Fatalf("handleUDPDNS did not exit cleanly after idle timeout")
	}
}

func buildRawIPv4UDP(srcIP, dstIP [4]byte, srcPort, dstPort uint16, payload []byte) []byte {
	udpLen := header.UDPMinimumSize + len(payload)
	totalLen := header.IPv4MinimumSize + udpLen
	pkt := make([]byte, totalLen)

	ip := header.IPv4(pkt)
	ip.Encode(&header.IPv4Fields{
		TotalLength: uint16(totalLen),
		TTL:         64,
		Protocol:    uint8(header.UDPProtocolNumber),
		SrcAddr:     tcpip.AddrFrom4(srcIP),
		DstAddr:     tcpip.AddrFrom4(dstIP),
	})
	ip.SetChecksum(^ip.CalculateChecksum())

	u := header.UDP(pkt[header.IPv4MinimumSize:])
	u.Encode(&header.UDPFields{
		SrcPort: srcPort,
		DstPort: dstPort,
		Length:  uint16(udpLen),
	})
	copy(pkt[header.IPv4MinimumSize+header.UDPMinimumSize:], payload)
	xsum := u.CalculateChecksum(checksum.Combine(
		header.PseudoHeaderChecksum(header.UDPProtocolNumber, tcpip.AddrFrom4(srcIP), tcpip.AddrFrom4(dstIP), uint16(udpLen)),
		checksum.Checksum(payload, 0),
	))
	if xsum != 0xffff {
		xsum = ^xsum
	}
	u.SetChecksum(xsum)
	return pkt
}

func buildRawIPv6UDP(srcIP, dstIP [16]byte, srcPort, dstPort uint16, payload []byte) []byte {
	udpLen := header.UDPMinimumSize + len(payload)
	totalLen := header.IPv6MinimumSize + udpLen
	pkt := make([]byte, totalLen)

	ip6 := header.IPv6(pkt)
	ip6.Encode(&header.IPv6Fields{
		PayloadLength:     uint16(udpLen),
		TransportProtocol: header.UDPProtocolNumber,
		HopLimit:          64,
		SrcAddr:           tcpip.AddrFrom16(srcIP),
		DstAddr:           tcpip.AddrFrom16(dstIP),
	})

	u := header.UDP(pkt[header.IPv6MinimumSize:])
	u.Encode(&header.UDPFields{
		SrcPort: srcPort,
		DstPort: dstPort,
		Length:  uint16(udpLen),
	})
	copy(pkt[header.IPv6MinimumSize+header.UDPMinimumSize:], payload)
	xsum := u.CalculateChecksum(checksum.Combine(
		header.PseudoHeaderChecksum(header.UDPProtocolNumber, tcpip.AddrFrom16(srcIP), tcpip.AddrFrom16(dstIP), uint16(udpLen)),
		checksum.Checksum(payload, 0),
	))
	if xsum != 0xffff {
		xsum = ^xsum
	}
	u.SetChecksum(xsum)
	return pkt
}

func TestGVisorUDPDNSRoundtrip(t *testing.T) {
	store := config.NewStore(t.TempDir())
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = false
	})
	m := NewManager(store, nil, nil, nil, nil)

	ep := channel.New(256, 1500, "")
	s := stack.New(stack.Options{
		NetworkProtocols: []stack.NetworkProtocolFactory{
			ipv4.NewProtocol,
			ipv6.NewProtocol,
		},
		TransportProtocols: []stack.TransportProtocolFactory{
			udp.NewProtocol,
		},
	})
	defer s.Close()
	defer ep.Close()

	if tcperr := s.CreateNIC(tunStackNICID, ep); tcperr != nil {
		t.Fatalf("CreateNIC failed: %v", tcperr)
	}
	_ = s.SetSpoofing(tunStackNICID, true)
	_ = s.SetPromiscuousMode(tunStackNICID, true)
	s.SetRouteTable([]tcpip.Route{
		{Destination: header.IPv4EmptySubnet, NIC: tunStackNICID},
		{Destination: header.IPv6EmptySubnet, NIC: tunStackNICID},
	})
	udpFwd := udp.NewForwarder(s, m.handleUDP)
	s.SetTransportProtocolHandler(udp.ProtocolNumber, udpFwd.HandlePacket)

	queryPayload := buildDNSQueryPacket("oa.stu.edu.cn", dnsmessage.TypeA)
	cases := []struct {
		name  string
		proto tcpip.NetworkProtocolNumber
		pkt   []byte
	}{
		{
			name:  "IPv4 to TUN DNS 198.19.254.2:53",
			proto: ipv4.ProtocolNumber,
			pkt:   buildRawIPv4UDP([4]byte{198, 19, 254, 1}, [4]byte{198, 19, 254, 2}, 54321, 53, queryPayload),
		},
		{
			name:  "IPv4 to external DNS 8.8.8.8:53",
			proto: ipv4.ProtocolNumber,
			pkt:   buildRawIPv4UDP([4]byte{198, 19, 254, 1}, [4]byte{8, 8, 8, 8}, 54322, 53, queryPayload),
		},
		{
			name:  "IPv6 to TUN DNS [fd19:8118::2]:53",
			proto: ipv6.ProtocolNumber,
			pkt: buildRawIPv6UDP(
				netip.MustParseAddr(tunAdapterIPv6).As16(),
				netip.MustParseAddr(tunAdapterDNS6).As16(),
				54323, 53, queryPayload,
			),
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pb := stack.NewPacketBuffer(stack.PacketBufferOptions{
				Payload: buffer.MakeWithData(tc.pkt),
			})
			ep.InjectInbound(tc.proto, pb)
			pb.DecRef()

			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			outPkt := ep.ReadContext(ctx)
			if outPkt == nil {
				t.Fatalf("timed out waiting for outbound DNS reply packet")
			}
			defer outPkt.DecRef()

			view := outPkt.ToView()
			defer view.Release()
			raw := view.AsSlice()
			if len(raw) < 28 {
				t.Fatalf("outbound packet too short: %d bytes", len(raw))
			}

			var dnsResp []byte
			switch raw[0] >> 4 {
			case 4:
				ip := header.IPv4(raw)
				if !ip.IsChecksumValid() {
					t.Fatalf("invalid IPv4 checksum in reply")
				}
				hlen := int(ip.HeaderLength())
				u := header.UDP(raw[hlen:])
				dnsResp = raw[hlen+header.UDPMinimumSize:]
				lenOK, csumOK := header.UDPValid(u, func() uint16 { return checksum.Checksum(dnsResp, 0) }, uint16(len(dnsResp)), ipv4.ProtocolNumber, ip.SourceAddress(), ip.DestinationAddress(), false)
				if !lenOK || !csumOK {
					t.Fatalf("invalid IPv4 UDP reply header (lenOK=%v csumOK=%v)", lenOK, csumOK)
				}
			case 6:
				ip6 := header.IPv6(raw)
				u := header.UDP(raw[header.IPv6MinimumSize:])
				dnsResp = raw[header.IPv6MinimumSize+header.UDPMinimumSize:]
				lenOK, csumOK := header.UDPValid(u, func() uint16 { return checksum.Checksum(dnsResp, 0) }, uint16(len(dnsResp)), ipv6.ProtocolNumber, ip6.SourceAddress(), ip6.DestinationAddress(), false)
				if !lenOK || !csumOK {
					t.Fatalf("invalid IPv6 UDP reply header (lenOK=%v csumOK=%v)", lenOK, csumOK)
				}
			default:
				t.Fatalf("unexpected IP version: %d", raw[0]>>4)
			}

			var p dnsmessage.Parser
			hdr, err := p.Start(dnsResp)
			if err != nil {
				t.Fatalf("parse DNS reply failed: %v", err)
			}
			if !hdr.Response || hdr.RCode != dnsmessage.RCodeSuccess {
				t.Fatalf("unexpected DNS reply header: resp=%v rcode=%v", hdr.Response, hdr.RCode)
			}
			_ = p.SkipAllQuestions()
			ans, err := p.AllAnswers()
			if err != nil || len(ans) != 1 {
				t.Fatalf("expected 1 FakeIP answer, got %d (err=%v)", len(ans), err)
			}
			gotIP := netip.AddrFrom4(ans[0].Body.(*dnsmessage.AResource).A)
			if !IsFakeIP(gotIP) {
				t.Fatalf("expected FakeIP answer, got %s", gotIP)
			}
		})
	}
}
