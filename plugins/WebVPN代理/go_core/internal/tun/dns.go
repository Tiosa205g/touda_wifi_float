package tun

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/netip"
	"strings"
	"sync"
	"time"

	"golang.org/x/net/dns/dnsmessage"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/router"
)

const (
	// TUN 虚拟网段选用 198.19.0.0/16（与 Clash 默认 198.18.0.0/16 及私网 10/172.16/192.168 完全错开）。
	tunAdapterIPv4 = "198.19.254.1"
	tunAdapterDNS4 = "198.19.254.2"
	tunAdapterIPv6 = "fd19:8118::1"
	fakeIPBaseUint = uint32(198<<24 | 19<<16 | 0<<8 | 10)
	fakeIPLimit    = uint32(16384) // 198.19.0.10 .. 198.19.64.x，环形复用，控制内存占用
	fakeIPTTL      = 5
)

// FakeIPPool 维护域名与 FakeIP (198.19.0.0/16) 的双向环形映射。
type FakeIPPool struct {
	mu       sync.RWMutex
	nextOff  uint32
	byDomain map[string]netip.Addr
	byIP     map[netip.Addr]string
	ring     []string
}

func NewFakeIPPool() *FakeIPPool {
	return &FakeIPPool{
		byDomain: make(map[string]netip.Addr, 1024),
		byIP:     make(map[netip.Addr]string, 1024),
		ring:     make([]string, fakeIPLimit),
	}
}

func IsFakeIP(ip netip.Addr) bool {
	if !ip.Is4() {
		return false
	}
	b := ip.As4()
	if b[0] != 198 || b[1] != 19 {
		return false
	}
	// 排除 .254.x（留给虚拟网卡和内部 DNS 地址）
	return b[2] < 254
}

func (p *FakeIPPool) Allocate(domain string) netip.Addr {
	key := strings.TrimRight(strings.ToLower(strings.TrimSpace(domain)), ".")
	if key == "" {
		return netip.Addr{}
	}
	p.mu.Lock()
	defer p.mu.Unlock()

	if ip, ok := p.byDomain[key]; ok {
		return ip
	}
	slot := p.nextOff % fakeIPLimit
	p.nextOff++

	raw := fakeIPBaseUint + slot
	var b [4]byte
	binary.BigEndian.PutUint32(b[:], raw)
	// 避开 .0 和 .255 结尾
	if b[3] == 0 || b[3] == 255 {
		slot = p.nextOff % fakeIPLimit
		p.nextOff++
		raw = fakeIPBaseUint + slot
		binary.BigEndian.PutUint32(b[:], raw)
	}
	ip := netip.AddrFrom4(b)
	if oldDomain := p.ring[slot]; oldDomain != "" {
		delete(p.byDomain, oldDomain)
	}
	if prevDomain, existed := p.byIP[ip]; existed && prevDomain != "" {
		delete(p.byDomain, prevDomain)
	}
	p.ring[slot] = key
	p.byDomain[key] = ip
	p.byIP[ip] = key
	return ip
}

func (p *FakeIPPool) Lookup(ip netip.Addr) (string, bool) {
	p.mu.RLock()
	defer p.mu.RUnlock()
	d, ok := p.byIP[ip]
	return d, ok
}

func (p *FakeIPPool) Clear() {
	p.mu.Lock()
	p.byDomain = make(map[string]netip.Addr, 1024)
	p.byIP = make(map[netip.Addr]string, 1024)
	p.ring = make([]string, fakeIPLimit)
	p.nextOff = 0
	p.mu.Unlock()
}

type dnsCacheEntry struct {
	ips       []netip.Addr
	expiresAt time.Time
}

// DNSHandler 处理 TUN 网卡内拦截到的 DNS 查询（支持 FakeIP、直连/阻断分流与物理网卡上游 DNS 转发）。
type DNSHandler struct {
	store       *config.Store
	pool        *FakeIPPool
	getUpstream func() []string
	dialer      func(ctx context.Context, network, addr string) (net.Conn, error)
	onLog       func(tag, level, format string, args ...any)
	onBlocked   func()

	cacheMu sync.RWMutex
	cache   map[string]dnsCacheEntry
}

func NewDNSHandler(
	store *config.Store,
	pool *FakeIPPool,
	getUpstream func() []string,
	dialer func(ctx context.Context, network, addr string) (net.Conn, error),
	onLog func(tag, level, format string, args ...any),
	onBlocked func(),
) *DNSHandler {
	return &DNSHandler{
		store:       store,
		pool:        pool,
		getUpstream: getUpstream,
		dialer:      dialer,
		onLog:       onLog,
		onBlocked:   onBlocked,
		cache:       make(map[string]dnsCacheEntry),
	}
}

func (h *DNSHandler) HandlePacket(rawQuery []byte) ([]byte, error) {
	var p dnsmessage.Parser
	hdr, err := p.Start(rawQuery)
	if err != nil {
		return nil, err
	}
	q, err := p.Question()
	if err != nil {
		return buildDNSError(hdr, dnsmessage.Question{}, dnsmessage.RCodeFormatError)
	}
	qname := strings.TrimRight(strings.ToLower(q.Name.String()), ".")
	if qname == "" {
		return buildDNSError(hdr, q, dnsmessage.RCodeFormatError)
	}

	cfg := h.store.Get()
	rt := router.New(cfg)

	// 1. 校园认证门户 a.stu.edu.cn 静态保底 1.1.1.2（防 Clash/外网 DNS 解析异常）
	if qname == "a.stu.edu.cn" {
		if q.Type == dnsmessage.TypeA {
			return buildDNSAResponse(hdr, q, [][4]byte{{1, 1, 1, 2}}, 30)
		}
		if q.Type == dnsmessage.TypeAAAA || q.Type == dnsmessage.Type(65) {
			return buildDNSEmptySuccess(hdr, q)
		}
	}

	decision := rt.Decide(qname)

	// 2. 命中 WebVPN 规则的域名 -> 返回 FakeIPv4，并屏蔽 AAAA/HTTPS(Type65) 以引导客户端走 IPv4 TCP
	if decision == router.RouteWebVPN {
		switch q.Type {
		case dnsmessage.TypeA:
			fakeIP := h.pool.Allocate(qname)
			if fakeIP.Is4() {
				h.cacheDomainRealCheck(qname)
				return buildDNSAResponse(hdr, q, [][4]byte{fakeIP.As4()}, fakeIPTTL)
			}
		case dnsmessage.TypeAAAA, dnsmessage.Type(65):
			return buildDNSEmptySuccess(hdr, q)
		}
	}

	// 3. 直连透传已关闭且非核心放行域名 -> 阻断 DNS（返回 REFUSED）
	if decision == router.RouteBlock {
		if h.onBlocked != nil {
			h.onBlocked()
		}
		if h.onLog != nil {
			h.onLog("BLOCK", "warn", "TUN DNS %s (%s) -> 已阻断（直连透传已关闭）", qname, q.Type.String())
		}
		return buildDNSError(hdr, q, dnsmessage.RCodeRefused)
	}

	// 4. 关键放行域名 (webvpn.stu.edu.cn / geetest) 或 直连透传开启：转发给物理网卡真实 DNS
	respBytes, err := h.forwardToUpstream(rawQuery)
	if err != nil {
		return buildDNSError(hdr, q, dnsmessage.RCodeServerFailure)
	}
	h.recordResolvedAResponse(qname, respBytes)
	return respBytes, nil
}

func (h *DNSHandler) cacheDomainRealCheck(qname string) {
	// no-op placeholder; real resolution is cached on demand by ResolveRealIPv4
	_ = qname
}

func (h *DNSHandler) recordResolvedAResponse(qname string, rawResp []byte) {
	var p dnsmessage.Parser
	if _, err := p.Start(rawResp); err != nil {
		return
	}
	if err := p.SkipAllQuestions(); err != nil {
		return
	}
	answers, err := p.AllAnswers()
	if err != nil || len(answers) == 0 {
		return
	}
	var ips []netip.Addr
	for _, ans := range answers {
		if ar, ok := ans.Body.(*dnsmessage.AResource); ok {
			ips = append(ips, netip.AddrFrom4(ar.A))
		}
	}
	if len(ips) > 0 {
		now := time.Now()
		h.cacheMu.Lock()
		if len(h.cache) >= 512 {
			for k, v := range h.cache {
				if now.After(v.expiresAt) {
					delete(h.cache, k)
				}
			}
			if len(h.cache) >= 512 {
				h.cache = make(map[string]dnsCacheEntry, 128)
			}
		}
		h.cache[qname] = dnsCacheEntry{ips: ips, expiresAt: now.Add(60 * time.Second)}
		h.cacheMu.Unlock()
	}
}

// ResolveRealIPv4 通过物理出口网卡解析真实 IPv4 地址（用于 FakeIP 回落直连透传场景）。
func (h *DNSHandler) ResolveRealIPv4(ctx context.Context, domain string) (netip.Addr, error) {
	key := strings.TrimRight(strings.ToLower(strings.TrimSpace(domain)), ".")
	if key == "" {
		return netip.Addr{}, fmt.Errorf("empty domain")
	}
	if ip, err := netip.ParseAddr(key); err == nil {
		return ip, nil
	}
	if key == "a.stu.edu.cn" {
		return netip.MustParseAddr("1.1.1.2"), nil
	}
	h.cacheMu.RLock()
	entry, ok := h.cache[key]
	h.cacheMu.RUnlock()
	if ok && time.Now().Before(entry.expiresAt) && len(entry.ips) > 0 {
		return entry.ips[0], nil
	}

	name, err := dnsmessage.NewName(key + ".")
	if err != nil {
		return netip.Addr{}, err
	}
	msg := dnsmessage.Message{
		Header: dnsmessage.Header{ID: uint16(time.Now().UnixNano()), RecursionDesired: true},
		Questions: []dnsmessage.Question{{
			Name:  name,
			Type:  dnsmessage.TypeA,
			Class: dnsmessage.ClassINET,
		}},
	}
	rawQuery, err := msg.Pack()
	if err != nil {
		return netip.Addr{}, err
	}
	rawResp, err := h.forwardToUpstreamWithContext(ctx, rawQuery)
	if err != nil {
		return netip.Addr{}, err
	}
	h.recordResolvedAResponse(key, rawResp)
	h.cacheMu.RLock()
	entry = h.cache[key]
	h.cacheMu.RUnlock()
	if len(entry.ips) == 0 {
		return netip.Addr{}, fmt.Errorf("no A record for %s", key)
	}
	return entry.ips[0], nil
}

func (h *DNSHandler) forwardToUpstream(rawQuery []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	return h.forwardToUpstreamWithContext(ctx, rawQuery)
}

func (h *DNSHandler) forwardToUpstreamWithContext(ctx context.Context, rawQuery []byte) ([]byte, error) {
	var servers []string
	if h.getUpstream != nil {
		servers = h.getUpstream()
	}
	if len(servers) == 0 {
		servers = []string{"223.5.5.5", "114.114.114.114"}
	}
	var lastErr error
	for _, srv := range servers {
		addr := srv
		if _, _, err := net.SplitHostPort(addr); err != nil {
			addr = net.JoinHostPort(strings.Trim(srv, "[]"), "53")
		}
		resp, err := h.exchangeUDP(ctx, addr, rawQuery)
		if err == nil && len(resp) >= 12 {
			// 若响应截断 (TC bit)，降级走 TCP DNS
			if resp[2]&0x02 != 0 {
				if tcpResp, terr := h.exchangeTCP(ctx, addr, rawQuery); terr == nil {
					return tcpResp, nil
				}
			}
			return resp, nil
		}
		lastErr = err
	}
	if lastErr == nil {
		lastErr = fmt.Errorf("no upstream DNS servers")
	}
	return nil, lastErr
}

func (h *DNSHandler) exchangeUDP(ctx context.Context, addr string, rawQuery []byte) ([]byte, error) {
	var conn net.Conn
	var err error
	if h.dialer != nil {
		conn, err = h.dialer(ctx, "udp4", addr)
	} else {
		conn, err = (&net.Dialer{Timeout: 3 * time.Second}).DialContext(ctx, "udp4", addr)
	}
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	if dl, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(dl)
	} else {
		_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
	}
	if _, err := conn.Write(rawQuery); err != nil {
		return nil, err
	}
	buf := make([]byte, 4096)
	n, err := conn.Read(buf)
	if err != nil {
		return nil, err
	}
	return buf[:n], nil
}

func (h *DNSHandler) exchangeTCP(ctx context.Context, addr string, rawQuery []byte) ([]byte, error) {
	var conn net.Conn
	var err error
	if h.dialer != nil {
		conn, err = h.dialer(ctx, "tcp4", addr)
	} else {
		conn, err = (&net.Dialer{Timeout: 3 * time.Second}).DialContext(ctx, "tcp4", addr)
	}
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	if dl, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(dl)
	}
	var lenBuf [2]byte
	binary.BigEndian.PutUint16(lenBuf[:], uint16(len(rawQuery)))
	if _, err := conn.Write(append(lenBuf[:], rawQuery...)); err != nil {
		return nil, err
	}
	if _, err := io.ReadFull(conn, lenBuf[:]); err != nil {
		return nil, err
	}
	respLen := int(binary.BigEndian.Uint16(lenBuf[:]))
	if respLen <= 0 || respLen > 65535 {
		return nil, fmt.Errorf("invalid tcp dns length %d", respLen)
	}
	resp := make([]byte, respLen)
	if _, err := io.ReadFull(conn, resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func buildDNSAResponse(reqHdr dnsmessage.Header, q dnsmessage.Question, ips [][4]byte, ttl uint32) ([]byte, error) {
	b := dnsmessage.NewBuilder(nil, dnsmessage.Header{
		ID:                 reqHdr.ID,
		Response:           true,
		OpCode:             reqHdr.OpCode,
		RecursionDesired:   reqHdr.RecursionDesired,
		RecursionAvailable: true,
		RCode:              dnsmessage.RCodeSuccess,
	})
	if err := b.StartQuestions(); err != nil {
		return nil, err
	}
	if err := b.Question(q); err != nil {
		return nil, err
	}
	if err := b.StartAnswers(); err != nil {
		return nil, err
	}
	for _, ip := range ips {
		if err := b.AResource(dnsmessage.ResourceHeader{
			Name:  q.Name,
			Type:  dnsmessage.TypeA,
			Class: dnsmessage.ClassINET,
			TTL:   ttl,
		}, dnsmessage.AResource{A: ip}); err != nil {
			return nil, err
		}
	}
	return b.Finish()
}

func buildDNSEmptySuccess(reqHdr dnsmessage.Header, q dnsmessage.Question) ([]byte, error) {
	return buildDNSError(reqHdr, q, dnsmessage.RCodeSuccess)
}

func buildDNSError(reqHdr dnsmessage.Header, q dnsmessage.Question, rcode dnsmessage.RCode) ([]byte, error) {
	b := dnsmessage.NewBuilder(nil, dnsmessage.Header{
		ID:                 reqHdr.ID,
		Response:           true,
		OpCode:             reqHdr.OpCode,
		RecursionDesired:   reqHdr.RecursionDesired,
		RecursionAvailable: true,
		RCode:              rcode,
	})
	if q.Name.Length > 0 {
		if err := b.StartQuestions(); err != nil {
			return nil, err
		}
		if err := b.Question(q); err != nil {
			return nil, err
		}
	}
	return b.Finish()
}
