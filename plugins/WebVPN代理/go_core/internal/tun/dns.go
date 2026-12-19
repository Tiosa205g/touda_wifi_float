package tun

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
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
	tunAdapterDNS6 = "fd19:8118::2"
	fakeIPBaseUint = uint32(198<<24 | 19<<16 | 0<<8 | 10)
	fakeIPLimit    = uint32(16384) // 198.19.0.10 .. 198.19.64.x，环形复用，控制内存占用
	fakeIPTTL      = 5

	dnsPerServerTimeout = 1500 * time.Millisecond
	dnsTotalTimeout     = 5 * time.Second
	dnsMinCacheTTL      = 5 * time.Second
	dnsMaxCacheTTL      = 5 * time.Minute
	dnsDefaultCacheTTL  = 60 * time.Second
	dnsCacheMaxEntries  = 512
	dnsRouterCacheTTL   = 5 * time.Second
	dnsBlockLogCooldown = 5 * time.Second

	dnsTypeSVCB  = dnsmessage.Type(64)
	dnsTypeHTTPS = dnsmessage.Type(65)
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

// IsReservedFakeOrBenchmarkIP 判断 IPv4 是否位于 198.18.0.0/15（含 Clash FakeIP 198.18/16 与本程序 198.19/16）。
func IsReservedFakeOrBenchmarkIP(ip netip.Addr) bool {
	ip = ip.Unmap()
	if !ip.Is4() {
		return false
	}
	b := ip.As4()
	return b[0] == 198 && (b[1] == 18 || b[1] == 19)
}

func isValidResolvedIP(ip netip.Addr) bool {
	ip = ip.Unmap()
	if !ip.IsValid() {
		return false
	}
	if ip.IsUnspecified() || ip.IsLoopback() || ip.IsLinkLocalUnicast() || ip.IsMulticast() {
		return false
	}
	if IsReservedFakeOrBenchmarkIP(ip) {
		return false
	}
	return true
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
	var slot uint32
	var b [4]byte
	for {
		slot = p.nextOff % fakeIPLimit
		p.nextOff++
		raw := fakeIPBaseUint + slot
		binary.BigEndian.PutUint32(b[:], raw)
		// 避开所有 .0 和 .255 结尾地址
		if b[3] != 0 && b[3] != 255 {
			break
		}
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
	ip = ip.Unmap()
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

type ipDomainEntry struct {
	domain    string
	expiresAt time.Time
}

type fakeIPExclusionKind int

const (
	exclNone fakeIPExclusionKind = iota
	exclNCSI4
	exclNCSI6
	exclForceDirect
	exclLocalLAN
	exclPureUDP
)

// DNSHandler 处理 TUN 网卡内拦截到的 DNS 查询（支持 FakeIP、直连/阻断分流与物理网卡上游 DNS 转发）。
type DNSHandler struct {
	store          *config.Store
	pool           *FakeIPPool
	getUpstream    func() []string
	dialer         func(ctx context.Context, network, addr string) (net.Conn, error)
	onLog          func(tag, level, format string, args ...any)
	onBlocked      func()
	isAutoBypassed func(host string) bool
	onBlockLog     func(key, format string, args ...any)

	perServerTimeout time.Duration
	txID             atomic.Uint32

	cacheMu    sync.RWMutex
	cache      map[string]dnsCacheEntry
	cache6     map[string]dnsCacheEntry
	ipToDomain map[netip.Addr]ipDomainEntry

	rtMu      sync.RWMutex
	rtCache   *router.Router
	rtCfgVer  uint64
	rtUpdated time.Time

	blockLogMu sync.Mutex
	blockLogAt map[string]time.Time
}

func NewDNSHandler(
	store *config.Store,
	pool *FakeIPPool,
	getUpstream func() []string,
	dialer func(ctx context.Context, network, addr string) (net.Conn, error),
	onLog func(tag, level, format string, args ...any),
	onBlocked func(),
) *DNSHandler {
	h := &DNSHandler{
		store:            store,
		pool:             pool,
		getUpstream:      getUpstream,
		dialer:           dialer,
		onLog:            onLog,
		onBlocked:        onBlocked,
		perServerTimeout: dnsPerServerTimeout,
		cache:            make(map[string]dnsCacheEntry),
		cache6:           make(map[string]dnsCacheEntry),
		ipToDomain:       make(map[netip.Addr]ipDomainEntry),
		blockLogAt:       make(map[string]time.Time),
	}
	var seed [4]byte
	if _, err := rand.Read(seed[:]); err == nil {
		h.txID.Store(binary.LittleEndian.Uint32(seed[:]))
	} else {
		h.txID.Store(uint32(time.Now().UnixNano()))
	}
	return h
}

// SetAutoBypassChecker 注入自动直连旁路判定回调，使已旁路主机不再分配 FakeIP。
func (h *DNSHandler) SetAutoBypassChecker(fn func(host string) bool) {
	h.isAutoBypassed = fn
}

// SetBlockLogFunc 注入限流阻断日志回调。
func (h *DNSHandler) SetBlockLogFunc(fn func(key, format string, args ...any)) {
	h.onBlockLog = fn
}

// ClearCache 清空真实 DNS A/AAAA 缓存及 IP->域名反查表。
func (h *DNSHandler) ClearCache() {
	h.cacheMu.Lock()
	h.cache = make(map[string]dnsCacheEntry)
	h.cache6 = make(map[string]dnsCacheEntry)
	h.ipToDomain = make(map[netip.Addr]ipDomainEntry)
	h.cacheMu.Unlock()
}

// LookupResolvedDomain 查询近期由物理上游 DNS 解析过的真实 IP 对应的域名（供 UDP QUIC 抑制识别）。
func (h *DNSHandler) LookupResolvedDomain(ip netip.Addr) (string, bool) {
	ip = ip.Unmap()
	if !ip.IsValid() {
		return "", false
	}
	now := time.Now()
	h.cacheMu.RLock()
	entry, ok := h.ipToDomain[ip]
	h.cacheMu.RUnlock()
	if !ok || now.After(entry.expiresAt) || entry.domain == "" {
		return "", false
	}
	return entry.domain, true
}

func (h *DNSHandler) nextTXID() uint16 {
	return uint16(h.txID.Add(1))
}

func (h *DNSHandler) getRouter(cfg config.Config) *router.Router {
	ver := uint64(0)
	if h.store != nil {
		ver = h.store.Version()
	}
	now := time.Now()
	h.rtMu.RLock()
	if h.rtCache != nil && h.rtCfgVer == ver && now.Sub(h.rtUpdated) < dnsRouterCacheTTL {
		rt := h.rtCache
		h.rtMu.RUnlock()
		return rt
	}
	h.rtMu.RUnlock()

	rt := router.New(cfg)
	h.rtMu.Lock()
	h.rtCache = rt
	h.rtCfgVer = ver
	h.rtUpdated = now
	h.rtMu.Unlock()
	return rt
}

func (h *DNSHandler) emitBlockedLog(key, format string, args ...any) {
	if h.onBlockLog != nil {
		h.onBlockLog(key, format, args...)
		return
	}
	if h.onLog == nil {
		return
	}
	now := time.Now()
	h.blockLogMu.Lock()
	if h.blockLogAt == nil {
		h.blockLogAt = make(map[string]time.Time)
	}
	if now.Sub(h.blockLogAt[key]) < dnsBlockLogCooldown {
		h.blockLogMu.Unlock()
		return
	}
	if len(h.blockLogAt) > dnsCacheMaxEntries {
		h.blockLogAt = make(map[string]time.Time)
	}
	h.blockLogAt[key] = now
	h.blockLogMu.Unlock()
	h.onLog("BLOCK", "warn", format, args...)
}

func (h *DNSHandler) HandlePacket(rawQuery []byte) ([]byte, error) {
	return h.HandlePacketProto(rawQuery, false)
}

func (h *DNSHandler) HandlePacketProto(rawQuery []byte, isTCP bool) ([]byte, error) {
	var p dnsmessage.Parser
	hdr, err := p.Start(rawQuery)
	if err != nil {
		return nil, err
	}
	if hdr.Response {
		return nil, fmt.Errorf("ignore dns response packet")
	}
	if hdr.OpCode != 0 {
		return buildDNSError(hdr, dnsmessage.Question{}, dnsmessage.RCodeNotImplemented)
	}
	q, err := p.Question()
	if err != nil {
		return buildDNSError(hdr, dnsmessage.Question{}, dnsmessage.RCodeFormatError)
	}
	qname := strings.TrimRight(strings.ToLower(q.Name.String()), ".")
	if qname == "" {
		return buildDNSError(hdr, q, dnsmessage.RCodeFormatError)
	}
	maxUDPSize := uint16(0)
	if !isTCP {
		maxUDPSize = extractEDNSUDPSize(rawQuery)
	}

	// Step 1: 禁用 Firefox DoH 与 Apple Private Relay 哨兵域名，引导自动回落至系统/TUN DNS
	if isDoHCanaryDomain(qname) {
		return buildDNSNegativeResponse(hdr, q, dnsmessage.RCodeNameError, fakeIPTTL)
	}

	// Step 2: 本地拦截 FakeIP 反向 PTR (*.19.198.in-addr.arpa) 与 TUN IPv6 DNS 反向 PTR (*.8.1.1.8.9.1.d.f.ip6.arpa)，绝不泄漏到公网 DNS
	if strings.HasSuffix(qname, ".19.198.in-addr.arpa") || qname == "19.198.in-addr.arpa" {
		if q.Type == dnsmessage.TypePTR {
			if ip, ok := parseFakeIPReversePTR(qname); ok && h.pool != nil {
				if domain, found := h.pool.Lookup(ip); found && domain != "" {
					if resp, perr := buildDNSPTRResponse(hdr, q, domain, fakeIPTTL); perr == nil {
						return resp, nil
					}
				}
			}
		}
		return buildDNSNegativeResponse(hdr, q, dnsmessage.RCodeNameError, fakeIPTTL)
	}
	if strings.HasSuffix(qname, ".8.1.1.8.9.1.d.f.ip6.arpa") || qname == "8.1.1.8.9.1.d.f.ip6.arpa" {
		return buildDNSNegativeResponse(hdr, q, dnsmessage.RCodeNameError, fakeIPTTL)
	}

	// Step 3: 校园认证门户 a.stu.edu.cn 静态保底 1.1.1.2（防 Clash/外网 DNS 解析异常）
	if qname == "a.stu.edu.cn" {
		if q.Type == dnsmessage.TypeA {
			return buildDNSAResponse(hdr, q, [][4]byte{{1, 1, 1, 2}}, 30)
		}
		return buildDNSEmptySuccessWithSOA(hdr, q, 30)
	}

	// Step 4: RFC 6761 localhost / *.localhost 本地直接应答
	if qname == "localhost" || strings.HasSuffix(qname, ".localhost") {
		switch q.Type {
		case dnsmessage.TypeA:
			return buildDNSAResponse(hdr, q, [][4]byte{{127, 0, 0, 1}}, 60)
		case dnsmessage.TypeAAAA:
			return buildDNSAAAAResponse(hdr, q, [][16]byte{netip.MustParseAddr("::1").As16()}, 60)
		default:
			return buildDNSEmptySuccessWithSOA(hdr, q, 60)
		}
	}

	cfg := h.store.Get()
	rt := h.getRouter(cfg)
	decision := rt.Decide(qname)

	// Step 5: 已自动旁路的主机与全局模式 FakeIP 排除列表
	if decision == router.RouteWebVPN {
		if h.isAutoBypassed != nil && h.isAutoBypassed(qname) {
			if cfg.DirectPassthrough {
				decision = router.RouteDirect
			} else {
				decision = router.RouteBlock
			}
		}
	}
	if decision == router.RouteWebVPN {
		switch classifyFakeIPExclusion(qname) {
		case exclNCSI4:
			if cfg.DirectPassthrough {
				decision = router.RouteDirect
			} else {
				if q.Type == dnsmessage.TypeA {
					return buildDNSAResponse(hdr, q, [][4]byte{{131, 107, 255, 255}}, 30)
				}
				return buildDNSEmptySuccessWithSOA(hdr, q, 30)
			}
		case exclNCSI6:
			if cfg.DirectPassthrough {
				decision = router.RouteDirect
			} else {
				if q.Type == dnsmessage.TypeAAAA {
					return buildDNSAAAAResponse(hdr, q, [][16]byte{netip.MustParseAddr("fd3e:4f5a:5b81::1").As16()}, 30)
				}
				return buildDNSEmptySuccessWithSOA(hdr, q, 30)
			}
		case exclForceDirect:
			decision = router.RouteDirect
		case exclLocalLAN:
			if cfg.DirectPassthrough || cfg.BypassLocalLAN {
				decision = router.RouteDirect
			} else {
				decision = router.RouteBlock
			}
		case exclPureUDP:
			if cfg.DirectPassthrough {
				decision = router.RouteDirect
			} else {
				decision = router.RouteBlock
			}
		}
	}

	// Step 6: 命中 WebVPN 规则的域名 -> 返回 FakeIPv4，并屏蔽 AAAA/SVCB/HTTPS/CNAME 以引导走 IPv4 TCP
	if decision == router.RouteWebVPN {
		switch q.Type {
		case dnsmessage.TypeA:
			fakeIP := h.pool.Allocate(qname)
			if fakeIP.Is4() {
				return buildDNSAResponse(hdr, q, [][4]byte{fakeIP.As4()}, fakeIPTTL)
			}
		case dnsmessage.TypeAAAA, dnsTypeSVCB, dnsTypeHTTPS, dnsmessage.TypeCNAME:
			return buildDNSEmptySuccessWithSOA(hdr, q, fakeIPTTL)
		default:
			if !cfg.DirectPassthrough {
				return buildDNSEmptySuccessWithSOA(hdr, q, fakeIPTTL)
			}
		}
	}

	// Step 7: 直连透传已关闭且非核心放行域名 -> 返回 NXDOMAIN + 短 TTL SOA（避免 REFUSED 触发 Windows 多网卡回退泄漏）
	if decision == router.RouteBlock {
		if h.onBlocked != nil {
			h.onBlocked()
		}
		h.emitBlockedLog("dns:"+qname, "TUN DNS %s (%s) -> 已阻断（直连透传已关闭）", qname, q.Type.String())
		return buildDNSNegativeResponse(hdr, q, dnsmessage.RCodeNameError, fakeIPTTL)
	}

	// Step 8: 关键放行域名或直连透传开启：转发给物理网卡真实 DNS
	respBytes, err := h.forwardToUpstreamProto(rawQuery, isTCP, maxUDPSize)
	if err != nil {
		return buildDNSError(hdr, q, dnsmessage.RCodeServerFailure)
	}
	h.recordResolvedResponse(qname, respBytes)
	return respBytes, nil
}

func isDoHCanaryDomain(qname string) bool {
	return qname == "use-application-dns.net" ||
		qname == "mask.icloud.com" ||
		qname == "mask-h2.icloud.com"
}

func parseFakeIPReversePTR(qname string) (netip.Addr, bool) {
	if !strings.HasSuffix(qname, ".in-addr.arpa") {
		return netip.Addr{}, false
	}
	prefix := strings.TrimSuffix(qname, ".in-addr.arpa")
	parts := strings.Split(prefix, ".")
	if len(parts) != 4 {
		return netip.Addr{}, false
	}
	var b [4]byte
	for i := 0; i < 4; i++ {
		v, err := strconv.Atoi(parts[3-i])
		if err != nil || v < 0 || v > 255 {
			return netip.Addr{}, false
		}
		b[i] = byte(v)
	}
	ip := netip.AddrFrom4(b)
	if !IsFakeIP(ip) {
		return netip.Addr{}, false
	}
	return ip, true
}

func classifyFakeIPExclusion(qname string) fakeIPExclusionKind {
	switch qname {
	case "dns.msftncsi.com":
		return exclNCSI4
	case "ipv6.msftncsi.com":
		return exclNCSI6
	case "localhost.ptlogin2.qq.com", "localhost.sec.qq.com":
		return exclForceDirect
	}
	if !strings.Contains(qname, ".") ||
		strings.HasSuffix(qname, ".local") ||
		strings.HasSuffix(qname, ".lan") ||
		strings.HasSuffix(qname, ".home.arpa") ||
		strings.HasSuffix(qname, ".localdomain") ||
		strings.HasSuffix(qname, ".in-addr.arpa") ||
		strings.HasSuffix(qname, ".ip6.arpa") {
		return exclLocalLAN
	}
	if strings.HasPrefix(qname, "stun.") ||
		strings.Contains(qname, ".stun.") ||
		qname == "time.windows.com" ||
		qname == "time.apple.com" ||
		qname == "time.nist.gov" ||
		strings.HasSuffix(qname, ".ntp.org") ||
		strings.HasPrefix(qname, "ntp.") {
		return exclPureUDP
	}
	return exclNone
}

func extractEDNSUDPSize(rawQuery []byte) uint16 {
	const defaultUDPSize = uint16(512)
	const maxClampedUDP = uint16(1400)
	var p dnsmessage.Parser
	if _, err := p.Start(rawQuery); err != nil {
		return defaultUDPSize
	}
	if err := p.SkipAllQuestions(); err != nil {
		return defaultUDPSize
	}
	if err := p.SkipAllAnswers(); err != nil {
		return defaultUDPSize
	}
	if err := p.SkipAllAuthorities(); err != nil {
		return defaultUDPSize
	}
	for {
		hdr, err := p.AdditionalHeader()
		if err != nil {
			break
		}
		if hdr.Type == dnsmessage.TypeOPT {
			size := uint16(hdr.Class)
			if size < defaultUDPSize {
				return defaultUDPSize
			}
			if size > maxClampedUDP {
				return maxClampedUDP
			}
			return size
		}
		if err := p.SkipAdditional(); err != nil {
			break
		}
	}
	return defaultUDPSize
}

func (h *DNSHandler) recordResolvedResponse(qname string, rawResp []byte) ([]netip.Addr, []netip.Addr) {
	v4, v6, ttl := parseResolvedRecords(rawResp)
	if len(v4) == 0 && len(v6) == 0 {
		return nil, nil
	}
	now := time.Now()
	expiresAt := now.Add(ttl)

	h.cacheMu.Lock()
	if len(v4) > 0 {
		pruneDNSCacheLocked(h.cache, now)
		h.cache[qname] = dnsCacheEntry{ips: v4, expiresAt: expiresAt}
	}
	if len(v6) > 0 {
		pruneDNSCacheLocked(h.cache6, now)
		h.cache6[qname] = dnsCacheEntry{ips: v6, expiresAt: expiresAt}
	}
	pruneIPDomainLocked(h.ipToDomain, now)
	for _, ip := range v4 {
		h.ipToDomain[ip] = ipDomainEntry{domain: qname, expiresAt: expiresAt}
	}
	for _, ip := range v6 {
		h.ipToDomain[ip] = ipDomainEntry{domain: qname, expiresAt: expiresAt}
	}
	h.cacheMu.Unlock()
	return v4, v6
}

func parseResolvedRecords(rawResp []byte) (v4 []netip.Addr, v6 []netip.Addr, ttl time.Duration) {
	var p dnsmessage.Parser
	hdr, err := p.Start(rawResp)
	if err != nil || !hdr.Response || hdr.RCode != dnsmessage.RCodeSuccess {
		return nil, nil, dnsDefaultCacheTTL
	}
	if err := p.SkipAllQuestions(); err != nil {
		return nil, nil, dnsDefaultCacheTTL
	}
	answers, err := p.AllAnswers()
	if err != nil || len(answers) == 0 {
		return nil, nil, dnsDefaultCacheTTL
	}
	var minTTL uint32
	for _, ans := range answers {
		switch body := ans.Body.(type) {
		case *dnsmessage.AResource:
			ip := netip.AddrFrom4(body.A)
			if isValidResolvedIP(ip) {
				v4 = append(v4, ip)
				if ans.Header.TTL > 0 && (minTTL == 0 || ans.Header.TTL < minTTL) {
					minTTL = ans.Header.TTL
				}
			}
		case *dnsmessage.AAAAResource:
			ip := netip.AddrFrom16(body.AAAA).Unmap()
			if isValidResolvedIP(ip) {
				v6 = append(v6, ip)
				if ans.Header.TTL > 0 && (minTTL == 0 || ans.Header.TTL < minTTL) {
					minTTL = ans.Header.TTL
				}
			}
		}
	}
	if minTTL == 0 {
		return v4, v6, dnsDefaultCacheTTL
	}
	ttl = time.Duration(minTTL) * time.Second
	if ttl < dnsMinCacheTTL {
		ttl = dnsMinCacheTTL
	} else if ttl > dnsMaxCacheTTL {
		ttl = dnsMaxCacheTTL
	}
	return v4, v6, ttl
}

func pruneDNSCacheLocked(m map[string]dnsCacheEntry, now time.Time) {
	if len(m) < dnsCacheMaxEntries {
		return
	}
	for k, v := range m {
		if now.After(v.expiresAt) {
			delete(m, k)
		}
	}
	if len(m) >= dnsCacheMaxEntries {
		clear(m)
	}
}

func pruneIPDomainLocked(m map[netip.Addr]ipDomainEntry, now time.Time) {
	if len(m) < dnsCacheMaxEntries {
		return
	}
	for k, v := range m {
		if now.After(v.expiresAt) {
			delete(m, k)
		}
	}
	if len(m) >= dnsCacheMaxEntries {
		clear(m)
	}
}

func (h *DNSHandler) lookupCachedIP(key string, wantV6 bool) (netip.Addr, bool) {
	now := time.Now()
	h.cacheMu.RLock()
	var entry dnsCacheEntry
	var ok bool
	if wantV6 {
		entry, ok = h.cache6[key]
	} else {
		entry, ok = h.cache[key]
	}
	h.cacheMu.RUnlock()
	if ok && now.Before(entry.expiresAt) && len(entry.ips) > 0 {
		return entry.ips[0], true
	}
	return netip.Addr{}, false
}

// ResolveRealIP 通过物理出口网卡解析真实 IP（支持双栈与纯 IPv6 回退），并拒绝 FakeIP 字面量。
func (h *DNSHandler) ResolveRealIP(ctx context.Context, network, domain string) (netip.Addr, error) {
	key := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(domain)), "[]"), ".")
	if key == "" {
		return netip.Addr{}, fmt.Errorf("empty domain")
	}
	if ip, err := netip.ParseAddr(key); err == nil {
		ip = ip.Unmap()
		if IsFakeIP(ip) || IsReservedFakeOrBenchmarkIP(ip) {
			return netip.Addr{}, fmt.Errorf("refusing reserved/fake IP %s", ip)
		}
		return ip, nil
	}
	if key == "a.stu.edu.cn" {
		if strings.HasSuffix(network, "6") {
			return netip.Addr{}, fmt.Errorf("no AAAA record for a.stu.edu.cn")
		}
		return netip.MustParseAddr("1.1.1.2"), nil
	}

	resolveType := func(qtype dnsmessage.Type) (netip.Addr, error) {
		wantV6 := qtype == dnsmessage.TypeAAAA
		if cached, ok := h.lookupCachedIP(key, wantV6); ok {
			return cached, nil
		}
		name, err := dnsmessage.NewName(key + ".")
		if err != nil {
			return netip.Addr{}, err
		}
		txID := h.nextTXID()
		msg := dnsmessage.Message{
			Header: dnsmessage.Header{ID: txID, RecursionDesired: true},
			Questions: []dnsmessage.Question{{
				Name:  name,
				Type:  qtype,
				Class: dnsmessage.ClassINET,
			}},
		}
		rawQuery, err := msg.Pack()
		if err != nil {
			return netip.Addr{}, err
		}
		rawResp, err := h.forwardToUpstreamWithContextProto(ctx, rawQuery, true, 0)
		if err != nil {
			return netip.Addr{}, err
		}
		v4, v6 := h.recordResolvedResponse(key, rawResp)
		if wantV6 {
			if len(v6) > 0 {
				return v6[0], nil
			}
			return netip.Addr{}, fmt.Errorf("no AAAA record for %s", key)
		}
		if len(v4) > 0 {
			return v4[0], nil
		}
		return netip.Addr{}, fmt.Errorf("no A record for %s", key)
	}

	switch {
	case strings.HasSuffix(network, "4"):
		return resolveType(dnsmessage.TypeA)
	case strings.HasSuffix(network, "6"):
		return resolveType(dnsmessage.TypeAAAA)
	default:
		ip4, err4 := resolveType(dnsmessage.TypeA)
		if err4 == nil && ip4.IsValid() {
			return ip4, nil
		}
		if ctx.Err() != nil {
			return netip.Addr{}, err4
		}
		if ip6, err6 := resolveType(dnsmessage.TypeAAAA); err6 == nil && ip6.IsValid() {
			return ip6, nil
		}
		return netip.Addr{}, err4
	}
}

// ResolveRealIPv4 通过物理出口网卡解析真实 IPv4 地址（用于 FakeIP 回落直连透传场景）。
func (h *DNSHandler) ResolveRealIPv4(ctx context.Context, domain string) (netip.Addr, error) {
	return h.ResolveRealIP(ctx, "ip4", domain)
}

func (h *DNSHandler) forwardToUpstreamProto(rawQuery []byte, isTCP bool, maxUDPSize uint16) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), dnsTotalTimeout)
	defer cancel()
	return h.forwardToUpstreamWithContextProto(ctx, rawQuery, isTCP, maxUDPSize)
}

func (h *DNSHandler) forwardToUpstreamWithContextProto(ctx context.Context, rawQuery []byte, isTCP bool, maxUDPSize uint16) ([]byte, error) {
	if len(rawQuery) < 12 {
		return nil, fmt.Errorf("dns query too short")
	}
	var servers []string
	if h.getUpstream != nil {
		servers = h.getUpstream()
	}
	if len(servers) == 0 {
		servers = []string{"223.5.5.5", "114.114.114.114"}
	}
	perTimeout := h.perServerTimeout
	if perTimeout <= 0 {
		perTimeout = dnsPerServerTimeout
	}

	var lastErr error
	var lastFallbackResp []byte
	for _, srv := range servers {
		if ctx.Err() != nil {
			break
		}
		addr := srv
		host := strings.Trim(srv, "[]")
		if hPart, _, err := net.SplitHostPort(addr); err != nil {
			addr = net.JoinHostPort(host, "53")
		} else {
			host = strings.Trim(hPart, "[]")
		}
		udpNet, tcpNet := "udp4", "tcp4"
		if ip, perr := netip.ParseAddr(host); perr == nil && ip.Unmap().Is6() {
			udpNet, tcpNet = "udp6", "tcp6"
		}

		perCtx, cancel := context.WithTimeout(ctx, perTimeout)
		resp, err := h.exchangeUDPNet(perCtx, udpNet, addr, rawQuery)
		if err == nil && isValidDNSResponse(rawQuery, resp) {
			rcode := dnsmessage.RCode(resp[3] & 0x0f)
			if rcode == dnsmessage.RCodeServerFailure || rcode == dnsmessage.RCodeRefused {
				lastFallbackResp = resp
				cancel()
				continue
			}
			// 若响应截断 (TC bit)：TCP/内部调用升级 TCP；UDP 客户端仅在 TCP 响应不超限时返回，否则原样透传 TC=1
			if resp[2]&0x02 != 0 {
				if tcpResp, terr := h.exchangeTCPNet(perCtx, tcpNet, addr, rawQuery); terr == nil && isValidDNSResponse(rawQuery, tcpResp) {
					tcpRCode := dnsmessage.RCode(tcpResp[3] & 0x0f)
					if tcpRCode == dnsmessage.RCodeServerFailure || tcpRCode == dnsmessage.RCodeRefused {
						lastFallbackResp = tcpResp
						cancel()
						continue
					}
					if isTCP || maxUDPSize == 0 || len(tcpResp) <= int(maxUDPSize) {
						cancel()
						return tcpResp, nil
					}
				}
			}
			cancel()
			return resp, nil
		}
		cancel()
		if err != nil {
			lastErr = err
		} else {
			lastErr = fmt.Errorf("invalid dns response from %s", addr)
		}
	}
	if len(lastFallbackResp) > 0 {
		return lastFallbackResp, nil
	}
	if lastErr == nil {
		lastErr = fmt.Errorf("no upstream DNS servers")
	}
	return nil, lastErr
}

func isValidDNSResponse(rawQuery, resp []byte) bool {
	if len(rawQuery) < 12 || len(resp) < 12 {
		return false
	}
	if resp[0] != rawQuery[0] || resp[1] != rawQuery[1] {
		return false
	}
	return resp[2]&0x80 != 0
}

func (h *DNSHandler) exchangeUDPNet(ctx context.Context, network, addr string, rawQuery []byte) ([]byte, error) {
	var conn net.Conn
	var err error
	if h.dialer != nil {
		conn, err = h.dialer(ctx, network, addr)
	} else {
		conn, err = (&net.Dialer{Timeout: dnsPerServerTimeout}).DialContext(ctx, network, addr)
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

func (h *DNSHandler) exchangeTCPNet(ctx context.Context, network, addr string, rawQuery []byte) ([]byte, error) {
	if len(rawQuery) > 65535 {
		return nil, fmt.Errorf("dns query too large for tcp: %d", len(rawQuery))
	}
	var conn net.Conn
	var err error
	if h.dialer != nil {
		conn, err = h.dialer(ctx, network, addr)
	} else {
		conn, err = (&net.Dialer{Timeout: dnsPerServerTimeout}).DialContext(ctx, network, addr)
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
	var lenBuf [2]byte
	binary.BigEndian.PutUint16(lenBuf[:], uint16(len(rawQuery)))
	frame := make([]byte, 2+len(rawQuery))
	copy(frame[:2], lenBuf[:])
	copy(frame[2:], rawQuery)
	if _, err := conn.Write(frame); err != nil {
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

func buildDNSAAAAResponse(reqHdr dnsmessage.Header, q dnsmessage.Question, ips [][16]byte, ttl uint32) ([]byte, error) {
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
		if err := b.AAAAResource(dnsmessage.ResourceHeader{
			Name:  q.Name,
			Type:  dnsmessage.TypeAAAA,
			Class: dnsmessage.ClassINET,
			TTL:   ttl,
		}, dnsmessage.AAAAResource{AAAA: ip}); err != nil {
			return nil, err
		}
	}
	return b.Finish()
}

func buildDNSPTRResponse(reqHdr dnsmessage.Header, q dnsmessage.Question, target string, ttl uint32) ([]byte, error) {
	ptrName, err := dnsmessage.NewName(strings.TrimRight(target, ".") + ".")
	if err != nil {
		return nil, err
	}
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
	if err := b.PTRResource(dnsmessage.ResourceHeader{
		Name:  q.Name,
		Type:  dnsmessage.TypePTR,
		Class: dnsmessage.ClassINET,
		TTL:   ttl,
	}, dnsmessage.PTRResource{PTR: ptrName}); err != nil {
		return nil, err
	}
	return b.Finish()
}

func buildDNSEmptySuccessWithSOA(reqHdr dnsmessage.Header, q dnsmessage.Question, ttl uint32) ([]byte, error) {
	return buildDNSNegativeResponse(reqHdr, q, dnsmessage.RCodeSuccess, ttl)
}

func buildDNSNegativeResponse(reqHdr dnsmessage.Header, q dnsmessage.Question, rcode dnsmessage.RCode, ttl uint32) ([]byte, error) {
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
		if err := b.StartAuthorities(); err != nil {
			return nil, err
		}
		ns := dnsmessage.MustNewName("ns.stu-webvpn.invalid.")
		mbox := dnsmessage.MustNewName("hostmaster.stu-webvpn.invalid.")
		if err := b.SOAResource(dnsmessage.ResourceHeader{
			Name:  q.Name,
			Type:  dnsmessage.TypeSOA,
			Class: dnsmessage.ClassINET,
			TTL:   ttl,
		}, dnsmessage.SOAResource{
			NS:      ns,
			MBox:    mbox,
			Serial:  1,
			Refresh: 60,
			Retry:   30,
			Expire:  120,
			MinTTL:  ttl,
		}); err != nil {
			return nil, err
		}
	}
	return b.Finish()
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
