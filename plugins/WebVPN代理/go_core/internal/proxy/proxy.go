package proxy

import (
	"bufio"
	"bytes"
	"compress/flate"
	"compress/gzip"
	"compress/zlib"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"html"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/logbuf"
	"stu-webvpn4all/internal/rewriter"
	"stu-webvpn4all/internal/router"
	"stu-webvpn4all/internal/sso"
	"stu-webvpn4all/internal/tap"
	"stu-webvpn4all/internal/traffic"
)

const maxRewriteBodyBytes = 5 * 1024 * 1024 // 超过 5MB 的文本也直接流式透传

var hopByHopHeaders = map[string]bool{
	"Connection":          true,
	"Keep-Alive":          true,
	"Proxy-Authenticate":  true,
	"Proxy-Authorization": true,
	"Proxy-Connection":    true,
	"Te":                  true,
	"Trailer":             true,
	"Transfer-Encoding":   true,
	"Upgrade":             true,
}

type Stats struct {
	Proxied     int64 `json:"proxied"`
	Direct      int64 `json:"direct"`
	WebSocket   int64 `json:"websocket"`
	ExpiredHits int64 `json:"expired_hits"`
	Blocked     int64 `json:"blocked"`
}

type DirectDialFunc func(ctx context.Context, network, addr string) (net.Conn, error)

type Server struct {
	store   *config.Store
	caMgr   *ca.Manager
	authMgr *auth.Manager
	tracker *traffic.Tracker
	logHub  *logbuf.Hub
	ssoMgr  *sso.Manager
	tapMgr  *tap.Manager

	mu           sync.Mutex
	ln           net.Listener
	httpSrv      *http.Server
	stopCh       chan struct{}
	boundAddr    string
	bridgeActive bool

	lastBlockLogMu sync.Mutex
	lastBlockLogAt map[string]time.Time

	dialMu     sync.RWMutex
	directDial DirectDialFunc

	directTransport  *http.Transport
	webvpnDirectTr   *http.Transport
	webvpnFallbackTr *http.Transport
	viaMu            sync.Mutex
	viaUpstreamKey   string
	webvpnViaTr      *http.Transport

	proxiedCount atomic.Int64
	directCount  atomic.Int64
	wsCount      atomic.Int64
	expiredCount atomic.Int64
	blockedCount atomic.Int64

	autoBypassMu    sync.RWMutex
	autoBypassHosts map[string]autoBypassEntry

	tlsFailedMu    sync.RWMutex
	tlsFailedHosts map[string]tlsFailedEntry

	tls12Mu         sync.RWMutex
	forceTLS12Hosts map[string]time.Time
}

type autoBypassEntry struct {
	Host      string    `json:"host"`
	Reason    string    `json:"reason"`
	ExpiresAt time.Time `json:"expires_at"`
}

// AutoBypassItem 暴露给控制面板展示当前自动识别并直连透传的主机列表。
type AutoBypassItem struct {
	Host   string `json:"host"`
	Reason string `json:"reason"`
}

type tlsFailedEntry struct {
	Host      string
	Reason    string
	Count     int
	ExpiresAt time.Time
}

// TLSFailedItem 暴露给控制面板展示近期 TLS 握手失败主机（支持一键加白名单直连）。
type TLSFailedItem struct {
	Host   string `json:"host"`
	Reason string `json:"reason"`
	Count  int    `json:"count"`
}

func NewServer(store *config.Store, caMgr *ca.Manager, authMgr *auth.Manager, tracker *traffic.Tracker) *Server {
	baseDialer := &net.Dialer{
		Timeout:   15 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	s := &Server{
		store:           store,
		caMgr:           caMgr,
		authMgr:         authMgr,
		tracker:         tracker,
		autoBypassHosts: make(map[string]autoBypassEntry),
		tlsFailedHosts:  make(map[string]tlsFailedEntry),
		forceTLS12Hosts: make(map[string]time.Time),
		lastBlockLogAt:  make(map[string]time.Time),
	}
	dialFn := func(ctx context.Context, network, addr string) (net.Conn, error) {
		s.dialMu.RLock()
		custom := s.directDial
		s.dialMu.RUnlock()
		if custom != nil {
			return custom(ctx, network, addr)
		}
		return baseDialer.DialContext(ctx, network, addr)
	}
	baseTr := func() *http.Transport {
		return &http.Transport{
			Proxy:                 nil, // 绝不读取系统环境变量代理，防止与自身/Clash 冲突
			DialContext:           dialFn,
			ForceAttemptHTTP2:     false,
			DisableCompression:    true,
			MaxIdleConns:          48,
			MaxIdleConnsPerHost:   12,
			IdleConnTimeout:       30 * time.Second,
			ResponseHeaderTimeout: 30 * time.Second,
		}
	}
	s.directTransport = baseTr()
	s.webvpnDirectTr = baseTr()
	fallbackTr := baseTr()
	fallbackTr.ResponseHeaderTimeout = 4 * time.Second
	s.webvpnFallbackTr = fallbackTr
	return s
}

// SetDirectDialContext 设置直连与直连网关的底层拨号器（用于在 TUN 开启时绑定物理出口网卡，避免回环）。
func (s *Server) SetDirectDialContext(fn DirectDialFunc) {
	s.dialMu.Lock()
	s.directDial = fn
	s.dialMu.Unlock()
}

// SetSSOManager injects the in-memory SSO session manager.
func (s *Server) SetSSOManager(m *sso.Manager) {
	s.dialMu.Lock()
	s.ssoMgr = m
	s.dialMu.Unlock()
}

func (s *Server) getSSOManager() *sso.Manager {
	s.dialMu.RLock()
	m := s.ssoMgr
	s.dialMu.RUnlock()
	return m
}

// SetTapManager injects the passive HTTP traffic tap manager.
func (s *Server) SetTapManager(m *tap.Manager) {
	s.dialMu.Lock()
	s.tapMgr = m
	s.dialMu.Unlock()
}

func (s *Server) getTapManager() *tap.Manager {
	s.dialMu.RLock()
	m := s.tapMgr
	s.dialMu.RUnlock()
	return m
}

// ShouldInterceptDirectSSO reports whether TUN should MITM host in direct mode
// for local SSO cookie injection.
func (s *Server) ShouldInterceptDirectSSO(host string) bool {
	m := s.getSSOManager()
	return m != nil && m.ShouldInterceptDirect(host, true)
}

// ShouldInterceptDirectTap reports whether direct-mode / local-bypass traffic
// to host:port should be sniffed and forwarded through the HTTP handler for passive tapping.
func (s *Server) ShouldInterceptDirectTap(host string, port int, isLocal bool) bool {
	m := s.getTapManager()
	return m != nil && m.ShouldInterceptDirect(host, port, isLocal)
}

// ShouldInterceptDirect reports whether host:port should be intercepted in direct mode
// for either SSO injection or passive HTTP tapping.
func (s *Server) ShouldInterceptDirect(host string, port int, isLocal bool) bool {
	if isLocal && s.ShouldInterceptDirectSSO(host) {
		return true
	}
	return s.ShouldInterceptDirectTap(host, port, isLocal)
}

func isLoopbackRemoteAddr(addr string) bool {
	host, _, err := net.SplitHostPort(strings.TrimSpace(addr))
	if err != nil {
		host = strings.TrimSpace(addr)
	}
	ip := net.ParseIP(strings.Trim(host, "[]"))
	return ip != nil && ip.IsLoopback()
}

func (s *Server) dialDirect(ctx context.Context, network, addr string) (net.Conn, error) {
	s.dialMu.RLock()
	custom := s.directDial
	s.dialMu.RUnlock()
	if custom != nil {
		return custom(ctx, network, addr)
	}
	return (&net.Dialer{Timeout: 15 * time.Second, KeepAlive: 30 * time.Second}).DialContext(ctx, network, addr)
}

func (s *Server) IsRunning() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ln != nil
}

func (s *Server) AddBlocked() {
	s.blockedCount.Add(1)
}

func (s *Server) emitBlockRateLimited(key, format string, args ...any) {
	now := time.Now()
	s.lastBlockLogMu.Lock()
	if s.lastBlockLogAt == nil {
		s.lastBlockLogAt = make(map[string]time.Time)
	}
	prev := s.lastBlockLogAt[key]
	if now.Sub(prev) < 5*time.Second {
		s.lastBlockLogMu.Unlock()
		return
	}
	if len(s.lastBlockLogAt) > 512 {
		s.lastBlockLogAt = make(map[string]time.Time)
	}
	s.lastBlockLogAt[key] = now
	s.lastBlockLogMu.Unlock()
	s.emitLog("BLOCK", "warn", format, args...)
}

func (s *Server) EmitLog(tag, level, format string, args ...any) {
	s.emitLog(tag, level, format, args...)
}

func (s *Server) SetLogHub(h *logbuf.Hub) {
	s.logHub = h
}

const autoBypassTTL = 30 * time.Minute

func (s *Server) IsAutoBypassed(host string) (string, bool) {
	return s.isAutoBypassed(host)
}

func (s *Server) isAutoBypassed(host string) (string, bool) {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	if key == "" {
		return "", false
	}
	now := time.Now()
	s.autoBypassMu.RLock()
	e, ok := s.autoBypassHosts[key]
	s.autoBypassMu.RUnlock()
	if !ok {
		return "", false
	}
	if now.After(e.ExpiresAt) {
		s.autoBypassMu.Lock()
		delete(s.autoBypassHosts, key)
		s.autoBypassMu.Unlock()
		return "", false
	}
	return e.Reason, true
}

func (s *Server) markAutoBypass(host, reason string) bool {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	if key == "" {
		return false
	}
	now := time.Now()
	s.autoBypassMu.Lock()
	if len(s.autoBypassHosts) >= 256 {
		for k, v := range s.autoBypassHosts {
			if now.After(v.ExpiresAt) {
				delete(s.autoBypassHosts, k)
			}
		}
		if len(s.autoBypassHosts) >= 256 {
			s.autoBypassHosts = make(map[string]autoBypassEntry, 64)
		}
	}
	_, existed := s.autoBypassHosts[key]
	s.autoBypassHosts[key] = autoBypassEntry{
		Host:      key,
		Reason:    reason,
		ExpiresAt: now.Add(autoBypassTTL),
	}
	s.autoBypassMu.Unlock()
	return !existed
}

func (s *Server) handleAutoBypassHTTP(w http.ResponseWriter, r *http.Request, cfg config.Config, scheme, host string, port int, isLocal bool) bool {
	reason, bypassed := s.isAutoBypassed(host)
	if !bypassed {
		return false
	}
	if cfg.DirectPassthrough {
		s.directCount.Add(1)
		s.forwardDirectWithClient(w, r, scheme, host, port, isLocal)
		return true
	}
	s.blockedCount.Add(1)
	s.emitLog("BLOCK", "warn", "%s %s:%d (%s) -> 直连透传已关闭，已阻断", strings.ToUpper(scheme), host, port, reason)
	http.Error(w, "Blocked by STU WebVPN direct rule", http.StatusForbidden)
	return true
}

// ListAutoBypassHosts 返回当前处于自动直连透传状态的主机列表。
func (s *Server) ListAutoBypassHosts() []AutoBypassItem {
	now := time.Now()
	s.autoBypassMu.RLock()
	items := make([]AutoBypassItem, 0, len(s.autoBypassHosts))
	for _, e := range s.autoBypassHosts {
		if now.Before(e.ExpiresAt) {
			items = append(items, AutoBypassItem{Host: e.Host, Reason: e.Reason})
		}
	}
	s.autoBypassMu.RUnlock()
	sort.Slice(items, func(i, j int) bool { return items[i].Host < items[j].Host })
	return items
}

// ClearAutoBypassHosts 清空临时自动直连缓存。
func (s *Server) ClearAutoBypassHosts() {
	s.autoBypassMu.Lock()
	s.autoBypassHosts = make(map[string]autoBypassEntry)
	s.autoBypassMu.Unlock()
}

func (s *Server) recordTLSFailure(host, reason string) int {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	if key == "" {
		return 0
	}
	now := time.Now()
	s.tlsFailedMu.Lock()
	if len(s.tlsFailedHosts) >= 256 {
		for k, v := range s.tlsFailedHosts {
			if now.After(v.ExpiresAt) {
				delete(s.tlsFailedHosts, k)
			}
		}
		if len(s.tlsFailedHosts) >= 256 {
			s.tlsFailedHosts = make(map[string]tlsFailedEntry, 64)
		}
	}
	e, ok := s.tlsFailedHosts[key]
	if !ok || now.After(e.ExpiresAt) {
		e = tlsFailedEntry{Host: key}
	}
	e.Count++
	e.Reason = reason
	e.ExpiresAt = now.Add(autoBypassTTL)
	s.tlsFailedHosts[key] = e
	s.tlsFailedMu.Unlock()
	return e.Count
}

// ListTLSFailedHosts 返回近期发生 TLS 握手失败/中断的主机列表，方便在面板一键加入直连名单。
func (s *Server) ListTLSFailedHosts() []TLSFailedItem {
	now := time.Now()
	s.tlsFailedMu.RLock()
	items := make([]TLSFailedItem, 0, len(s.tlsFailedHosts))
	for _, e := range s.tlsFailedHosts {
		if now.Before(e.ExpiresAt) {
			items = append(items, TLSFailedItem{Host: e.Host, Reason: e.Reason, Count: e.Count})
		}
	}
	s.tlsFailedMu.RUnlock()
	sort.Slice(items, func(i, j int) bool { return items[i].Host < items[j].Host })
	return items
}

// RemoveTLSFailedHost 在用户将该主机加入直连名单后从失败提示列表移除。
func (s *Server) RemoveTLSFailedHost(host string) {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	s.tlsFailedMu.Lock()
	delete(s.tlsFailedHosts, key)
	s.tlsFailedMu.Unlock()
}

// ClearTLSFailedHosts 清空近期 TLS 握手失败列表。
func (s *Server) ClearTLSFailedHosts() {
	s.tlsFailedMu.Lock()
	s.tlsFailedHosts = make(map[string]tlsFailedEntry)
	s.tlsFailedMu.Unlock()
}

func (s *Server) isForceTLS12(host string) bool {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	if key == "" {
		return false
	}
	s.tls12Mu.RLock()
	exp, ok := s.forceTLS12Hosts[key]
	s.tls12Mu.RUnlock()
	return ok && time.Now().Before(exp)
}

func (s *Server) markForceTLS12(host string) bool {
	key := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	if key == "" {
		return false
	}
	now := time.Now()
	s.tls12Mu.Lock()
	if len(s.forceTLS12Hosts) >= 256 {
		for k, exp := range s.forceTLS12Hosts {
			if now.After(exp) {
				delete(s.forceTLS12Hosts, k)
			}
		}
		if len(s.forceTLS12Hosts) >= 256 {
			s.forceTLS12Hosts = make(map[string]time.Time, 64)
		}
	}
	_, existed := s.forceTLS12Hosts[key]
	s.forceTLS12Hosts[key] = now.Add(60 * time.Minute)
	s.tls12Mu.Unlock()
	return !existed
}

func (s *Server) emitLog(tag, level, format string, args ...any) {
	if s.logHub == nil {
		return
	}
	s.logHub.Add(tag, level, fmt.Sprintf(format, args...))
}

func shortDisplayURL(scheme, host string, port int, u *url.URL) string {
	hostPort := host
	if !rewriter.IsDefaultPort(scheme, port) {
		hostPort = net.JoinHostPort(host, strconv.Itoa(port))
	}
	p := u.RequestURI()
	if p == "" {
		p = "/"
	}
	full := scheme + "://" + hostPort + p
	if len(full) > 110 {
		return full[:107] + "..."
	}
	return full
}

func statusLevel(code int) string {
	switch {
	case code >= 500:
		return "err"
	case code >= 400:
		return "warn"
	default:
		return "ok"
	}
}

func (s *Server) Stats() Stats {
	return Stats{
		Proxied:     s.proxiedCount.Load(),
		Direct:      s.directCount.Load(),
		WebSocket:   s.wsCount.Load(),
		ExpiredHits: s.expiredCount.Load(),
		Blocked:     s.blockedCount.Load(),
	}
}

func (s *Server) ListenAddr() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.boundAddr
}

func (s *Server) desiredBindAddr() string {
	cfg := s.store.Get()
	host := "127.0.0.1"
	if cfg.AllowLAN {
		host = "0.0.0.0"
	}
	return fmt.Sprintf("%s:%d", host, cfg.ProxyPort)
}

func (s *Server) IsBridgeActive() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.ln != nil && s.bridgeActive
}

func (s *Server) Start() error {
	return s.restartOnAddr(s.desiredBindAddr(), false)
}

// StartLoopbackBridge 在用户关闭了代理模式但同时开启 TUN 与 Clash TUN 时，临时启动仅限 127.0.0.1 的回环接力端口供 Clash 分流。
func (s *Server) StartLoopbackBridge() error {
	s.mu.Lock()
	if s.ln != nil {
		s.mu.Unlock()
		return nil
	}
	s.mu.Unlock()
	cfg := s.store.Get()
	return s.restartOnAddr(fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort), true)
}

// StopLoopbackBridge 仅关闭临时 Clash 回环接力监听；若用户已手动开启完整代理模式则不受影响。
func (s *Server) StopLoopbackBridge() {
	s.mu.Lock()
	isBridge := s.bridgeActive
	s.mu.Unlock()
	if !isBridge {
		return
	}
	s.Stop()
}

// ReloadBind 当 allow_lan 或端口变更时，热切换监听地址 (127.0.0.1 <-> 0.0.0.0)。
func (s *Server) ReloadBind() error {
	want := s.desiredBindAddr()
	s.mu.Lock()
	cur := s.boundAddr
	isBridge := s.bridgeActive
	s.mu.Unlock()
	if cur == want && !isBridge {
		return nil
	}
	return s.restartOnAddr(want, false)
}

func (s *Server) restartOnAddr(addr string, asBridge bool) error {
	s.mu.Lock()
	oldSrv := s.httpSrv
	oldLn := s.ln
	oldStopCh := s.stopCh
	s.httpSrv = nil
	s.ln = nil
	s.stopCh = nil
	s.boundAddr = ""
	s.bridgeActive = false
	s.mu.Unlock()

	if oldStopCh != nil {
		close(oldStopCh)
	}
	if oldSrv != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		_ = oldSrv.Shutdown(ctx)
		cancel()
	}
	if oldLn != nil {
		_ = oldLn.Close()
	}

	rawLn, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	stopCh := make(chan struct{})
	mixedLn := newMixedListener(rawLn, func(c net.Conn) {
		s.handleSOCKS5Conn(c, stopCh)
	})
	srv := &http.Server{
		Handler:           http.HandlerFunc(s.handleProxyRequest),
		ReadHeaderTimeout: 30 * time.Second,
	}

	s.mu.Lock()
	s.ln = mixedLn
	s.httpSrv = srv
	s.stopCh = stopCh
	s.boundAddr = rawLn.Addr().String()
	s.bridgeActive = asBridge
	s.mu.Unlock()

	go func() {
		if err := srv.Serve(mixedLn); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			log.Printf("[代理服务] Serve 结束: %v", err)
		}
	}()
	return nil
}

func (s *Server) Stop() {
	s.mu.Lock()
	srv := s.httpSrv
	ln := s.ln
	stopCh := s.stopCh
	s.httpSrv = nil
	s.ln = nil
	s.stopCh = nil
	s.boundAddr = ""
	s.bridgeActive = false
	s.mu.Unlock()

	if stopCh != nil {
		close(stopCh)
	}
	if srv != nil {
		srv.SetKeepAlivesEnabled(false)
		ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
		_ = srv.Shutdown(ctx)
		cancel()
		_ = srv.Close()
	}
	if ln != nil {
		_ = ln.Close()
	}
	s.directTransport.CloseIdleConnections()
	s.webvpnDirectTr.CloseIdleConnections()
	s.webvpnFallbackTr.CloseIdleConnections()
}

// ---- 顶层 HTTP Proxy 入口 ----

func (s *Server) handleProxyRequest(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodConnect {
		s.handleConnect(w, r)
		return
	}
	isLocal := isLoopbackRemoteAddr(r.RemoteAddr)
	host, port := splitHostPortDefault(r.URL.Host, r.Host, 80)
	if host == "" {
		http.Error(w, "Missing target host", http.StatusBadRequest)
		return
	}
	cfg := s.store.Get()
	rt := router.New(cfg)
	switch rt.Decide(host) {
	case router.RouteBlock:
		s.blockedCount.Add(1)
		s.emitLog("BLOCK", "warn", "HTTP %s:%d -> 已阻断直连流量（直连透传已关闭）", host, port)
		http.Error(w, "Blocked by STU WebVPN direct rule (direct passthrough disabled)", http.StatusForbidden)
		return
	case router.RouteBypass, router.RouteDirect:
		s.directCount.Add(1)
		s.forwardDirectWithClient(w, r, "http", host, port, isLocal)
		return
	default:
		if s.handleAutoBypassHTTP(w, r, cfg, "http", host, port, isLocal) {
			return
		}
		s.forwardViaWebVPNWithClient(w, r, cfg, "http", host, port, isLocal)
	}
}

// ---- HTTPS CONNECT：非 WebVPN 纯 TCP 透传/阻断，WebVPN 动态 MITM (支持 HTTP/1.1 + HTTP/2 + WSS) ----

func (s *Server) handleConnect(w http.ResponseWriter, r *http.Request) {
	isLocal := isLoopbackRemoteAddr(r.RemoteAddr)
	origHost, origPort := splitHostPortDefault(r.Host, r.URL.Host, 443)
	if origHost == "" {
		http.Error(w, "Invalid CONNECT target", http.StatusBadRequest)
		return
	}

	cfg := s.store.Get()
	rt := router.New(cfg)
	decision := rt.Decide(origHost)
	if decision == router.RouteBlock {
		s.blockedCount.Add(1)
		s.emitLog("BLOCK", "warn", "CONNECT %s:%d -> 已阻断直连流量（直连透传已关闭）", origHost, origPort)
		http.Error(w, "Blocked by STU WebVPN direct rule", http.StatusForbidden)
		return
	}

	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "Hijacking not supported", http.StatusInternalServerError)
		return
	}
	clientConn, bufRW, err := hj.Hijack()
	if err != nil {
		return
	}
	if _, err := clientConn.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n")); err != nil {
		clientConn.Close()
		return
	}

	// 若 bufio.Reader 里已有客户端预读字节，封装出来避免丢首包
	wrappedClient := wrapBufferedConn(clientConn, bufRW.Reader)
	s.routeTunnelConn(wrappedClient, origHost, origPort, cfg, decision, "CONNECT", isLocal)
}

// routeTunnelConn 统一处理来自 HTTP CONNECT 与 SOCKS5 CONNECT 的 TCP 隧道分流与协议嗅探。
func (s *Server) routeTunnelConn(clientConn net.Conn, origHost string, origPort int, cfg config.Config, decision router.RouteDecision, protoLabel string, isLocal bool) {
	// 1. 非 WebVPN 流量或已自动识别为不兼容 MITM / 网关失败的主机：按直连规则处理
	//    若开启了直连模式 SSO 定向同步或被动 HTTP Tap 定向监听且命中目标主机，则继续嗅探进入 HTTP 管线。
	if decision == router.RouteBypass {
		rt := router.New(cfg)
		if rt.IsEssentialDirect(origHost) || !s.ShouldInterceptDirectTap(origHost, origPort, isLocal) {
			s.passthroughRawTCP(clientConn, origHost, origPort, "直连透传")
			return
		}
	}
	if decision == router.RouteDirect {
		if !s.ShouldInterceptDirect(origHost, origPort, isLocal) {
			s.passthroughRawTCP(clientConn, origHost, origPort, "直连透传")
			return
		}
	}
	if decision == router.RouteWebVPN {
		if reason, bypassed := s.isAutoBypassed(origHost); bypassed {
			if cfg.DirectPassthrough {
				s.passthroughRawTCP(clientConn, origHost, origPort, "自动直连:"+reason)
			} else {
				s.blockedCount.Add(1)
				s.emitLog("BLOCK", "warn", "%s %s:%d (%s) -> 直连透传已关闭，已阻断", protoLabel, origHost, origPort, reason)
				clientConn.Close()
			}
			return
		}
	}

	// 2. 首包协议嗅探：
	//    - 0x16: 标准 TLS ClientHello -> 进入 HTTPS MITM
	//    - 明文 HTTP 方法 (GET/HEAD/POST/PUT/DELETE/OPTIONS/PATCH):
	//      Clash (mihomo) 通过 CONNECT / SOCKS5 访问 HTTP 80 端口时会在隧道内发送明文 HTTP，
	//      因此用纯 HTTP Server 解包并转发给学校 WebVPN，确保 Clash Ping 测速与所有 HTTP 80 站点正常通行
	//    - 非 TLS / 非 HTTP 协议或客户端不先发首包（服务端先发欢迎帧）：按直连规则处理（开启透传则直连，关闭则阻断）
	peekReader := bufio.NewReader(clientConn)
	_ = clientConn.SetReadDeadline(time.Now().Add(1000 * time.Millisecond))
	firstBytes, peekErr := peekReader.Peek(1)
	_ = clientConn.SetReadDeadline(time.Time{})
	if peekErr != nil {
		var ne net.Error
		if errors.As(peekErr, &ne) && ne.Timeout() {
			sniffedClient := wrapBufferedConn(clientConn, peekReader)
			if cfg.DirectPassthrough {
				s.passthroughRawTCP(sniffedClient, origHost, origPort, "无HTTP/TLS首包直连透传")
				return
			}
			s.blockedCount.Add(1)
			s.emitLog("BLOCK", "warn", "%s %s:%d (无HTTP/TLS首包，非WebVPN协议) -> 已阻断（直连透传已关闭）", protoLabel, origHost, origPort)
			sniffedClient.Close()
			return
		}
		clientConn.Close()
		return
	}
	sniffedClient := wrapBufferedConn(clientConn, peekReader)
	if firstBytes[0] != 0x16 {
		if isPlainHTTPPrefix(peekReader, firstBytes[0]) {
			s.servePlainHTTPConn(sniffedClient, origHost, origPort, isLocal)
			return
		}
		if cfg.DirectPassthrough {
			s.passthroughRawTCP(sniffedClient, origHost, origPort, "非WebVPN协议直连透传")
			return
		}
		s.blockedCount.Add(1)
		s.emitLog("BLOCK", "warn", "%s %s:%d 收到非 TLS/HTTP 协议首字节 (0x%02x)，直连透传已关闭已阻断（防消耗校园网流量）", protoLabel, origHost, origPort, firstBytes[0])
		sniffedClient.Close()
		return
	}

	// 3. WebVPN 或直连定向 SSO 流量：使用动态签发证书在本地解开 TLS（支持 HTTP/2 与 HTTP/1.1）
	s.serveTLSConn(sniffedClient, origHost, origPort, isLocal)
}

// HandleTUNConn 由 TUN 虚拟网卡转发引擎调用：将可走 WebVPN 或定向 SSO 的 TLS / 明文 HTTP 连接接入统一管线。
func (s *Server) HandleTUNConn(clientConn net.Conn, origHost string, origPort int, isTLS bool, isPlainHTTP bool) {
	if isTLS {
		s.serveTLSConn(clientConn, origHost, origPort, true)
		return
	}
	if isPlainHTTP {
		s.servePlainHTTPConn(clientConn, origHost, origPort, true)
		return
	}
	_ = clientConn.Close()
}

func (s *Server) servePlainHTTPConn(clientConn net.Conn, origHost string, origPort int, isLocal bool) {
	plainSrv := &http.Server{
		ErrorLog: log.New(io.Discard, "", 0),
		Handler: http.HandlerFunc(func(mw http.ResponseWriter, mr *http.Request) {
			reqHost, reqPort := splitHostPortDefault(mr.Host, origHost, origPort)
			curCfg := s.store.Get()
			curRt := router.New(curCfg)
			switch curRt.Decide(reqHost) {
			case router.RouteBlock:
				s.blockedCount.Add(1)
				s.emitLog("BLOCK", "warn", "HTTP %s:%d -> 已阻断直连流量（直连透传已关闭）", reqHost, reqPort)
				http.Error(mw, "Blocked by STU WebVPN direct rule", http.StatusForbidden)
			case router.RouteBypass, router.RouteDirect:
				s.directCount.Add(1)
				s.forwardDirectWithClient(mw, mr, "http", reqHost, reqPort, isLocal)
			default:
				if s.handleAutoBypassHTTP(mw, mr, curCfg, "http", reqHost, reqPort, isLocal) {
					return
				}
				s.forwardViaWebVPNWithClient(mw, mr, curCfg, "http", reqHost, reqPort, isLocal)
			}
		}),
		ReadHeaderTimeout: 30 * time.Second,
		IdleTimeout:       90 * time.Second,
	}
	_ = plainSrv.Serve(newSingleConnListener(clientConn))
}

func (s *Server) serveTLSConn(clientConn net.Conn, origHost string, origPort int, isLocal bool) {
	var helloMu sync.Mutex
	var helloInfo struct {
		sni      string
		alpn     []string
		versions []uint16
		ciphers  int
		used12   bool
	}
	useTLS12 := s.isForceTLS12(origHost)
	buildTLSConfig := func(force12 bool) *tls.Config {
		cfg := &tls.Config{
			NextProtos:             []string{"h2", "http/1.1"},
			SessionTicketsDisabled: true,
			// 禁用 Go 1.26+ 默认后量子 MLKEM 曲线，兼容老版本 OpenSSL/C++ 客户端
			CurvePreferences: []tls.CurveID{tls.X25519, tls.CurveP256, tls.CurveP384},
			GetCertificate: func(hello *tls.ClientHelloInfo) (*tls.Certificate, error) {
				if hello != nil && hello.ServerName != "" {
					return s.caMgr.GetCertificateForHosts(origHost, hello.ServerName)
				}
				return s.caMgr.GetCertificateForHosts(origHost)
			},
		}
		if force12 {
			cfg.MaxVersion = tls.VersionTLS12
		}
		return cfg
	}

	tlsCfg := buildTLSConfig(useTLS12)
	tlsCfg.GetConfigForClient = func(hello *tls.ClientHelloInfo) (*tls.Config, error) {
		force12 := useTLS12
		if hello != nil {
			if hello.ServerName != "" && s.isForceTLS12(hello.ServerName) {
				force12 = true
			}
			helloMu.Lock()
			helloInfo.sni = hello.ServerName
			helloInfo.alpn = append([]string(nil), hello.SupportedProtos...)
			helloInfo.versions = append([]uint16(nil), hello.SupportedVersions...)
			helloInfo.ciphers = len(hello.CipherSuites)
			helloInfo.used12 = force12
			helloMu.Unlock()
		}
		if force12 && !useTLS12 {
			return buildTLSConfig(true), nil
		}
		return nil, nil
	}

	var handledReqs atomic.Int32
	var tlsErrLogged atomic.Bool

	errObs := &tlsHandshakeObserver{
		srv:      s,
		origHost: origHost,
		origPort: origPort,
		onLogged: func() { tlsErrLogged.Store(true) },
		getHelloSummary: func() (string, string, bool) {
			helloMu.Lock()
			defer helloMu.Unlock()
			var vers []string
			for _, v := range helloInfo.versions {
				vers = append(vers, formatTLSVersion(v))
			}
			modeTag := "TLS1.3"
			if helloInfo.used12 {
				modeTag = "TLS1.2"
			}
			detail := fmt.Sprintf("Srv:%s Vers:[%s] ALPN:[%s] Ciphers:%d",
				modeTag, strings.Join(vers, ","), strings.Join(helloInfo.alpn, ","), helloInfo.ciphers)
			return helloInfo.sni, detail, helloInfo.used12
		},
	}

	mitmSrv := &http.Server{
		TLSConfig: tlsCfg,
		ErrorLog:  log.New(errObs, "", 0),
		ConnState: func(_ net.Conn, state http.ConnState) {
			if state == http.StateClosed && handledReqs.Load() == 0 && !tlsErrLogged.Load() {
				// 过滤 Chrome/Edge 浏览器正常的空闲预连接 (Preconnect，带 TLS GREASE 版本号 0x?a?a 且 ALPN 含 h2)
				helloMu.Lock()
				isBrowserPreconnect := hasTLSGreaseVersion(helloInfo.versions)
				helloMu.Unlock()
				if isBrowserPreconnect {
					return
				}
				sni, detail, _ := errObs.getHelloSummary()
				target := net.JoinHostPort(origHost, strconv.Itoa(origPort))
				if sni != "" && !strings.EqualFold(sni, origHost) {
					target = fmt.Sprintf("%s (SNI:%s)", target, sni)
				}
				curCfg := s.store.Get()
				campusCfg := curCfg
				campusCfg.Mode = config.ModeCampus
				campusRt := router.New(campusCfg)
				count := s.recordTLSFailure(origHost, "TLS后未发HTTP即断开")
				if sni != "" && !strings.EqualFold(sni, origHost) {
					s.recordTLSFailure(sni, "TLS后未发HTTP即断开")
				}
				if curCfg.DirectPassthrough && count >= 2 && !campusRt.ShouldProxy(origHost) && s.caMgr.IsInstalledInWindows() {
					reason := "非HTTP/TLS拒连"
					added := s.markAutoBypass(origHost, reason)
					if sni != "" && !strings.EqualFold(sni, origHost) {
						s.markAutoBypass(sni, reason)
					}
					if added {
						s.emitLog("DIRECT", "warn", "TLS %s (%s) 多次未完成 HTTP 请求即断开，已自动切入直连透传", target, detail)
						return
					}
				}
				s.emitLog("SYS", "warn", "TLS %s (%s) 未完成 HTTP 请求即断开（可能是非 HTTP 协议或客户端不信任本地证书）", target, detail)
			}
		},
		Handler: http.HandlerFunc(func(mw http.ResponseWriter, mr *http.Request) {
			handledReqs.Add(1)
			reqHost, reqPort := splitHostPortDefault(mr.Host, origHost, origPort)
			curCfg := s.store.Get()
			curRt := router.New(curCfg)
			switch curRt.Decide(reqHost) {
			case router.RouteBlock:
				s.blockedCount.Add(1)
				s.emitLog("BLOCK", "warn", "HTTPS %s:%d -> 已阻断直连流量（直连透传已关闭）", reqHost, reqPort)
				http.Error(mw, "Blocked by STU WebVPN direct rule", http.StatusForbidden)
			case router.RouteBypass, router.RouteDirect:
				s.directCount.Add(1)
				s.forwardDirectWithClient(mw, mr, "https", reqHost, reqPort, isLocal)
			default:
				if s.handleAutoBypassHTTP(mw, mr, curCfg, "https", reqHost, reqPort, isLocal) {
					return
				}
				s.forwardViaWebVPNWithClient(mw, mr, curCfg, "https", reqHost, reqPort, isLocal)
			}
		}),
		ReadHeaderTimeout: 30 * time.Second,
		IdleTimeout:       90 * time.Second,
	}

	ln := newSingleConnListener(clientConn)
	_ = mitmSrv.ServeTLS(ln, "", "")
}

func (s *Server) passthroughRawTCP(clientConn net.Conn, origHost string, origPort int, reason string) {
	s.directCount.Add(1)
	targetAddr := net.JoinHostPort(origHost, strconv.Itoa(origPort))
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	upConn, err := s.dialDirect(ctx, "tcp", targetAddr)
	cancel()
	if err != nil {
		s.emitLog("DIRECT", "err", "TCP %s -> 直连失败: %v", targetAddr, err)
		clientConn.Close()
		return
	}
	s.emitLog("DIRECT", "info", "TCP %s (%s)", targetAddr, reason)
	s.pipeBidirectional(clientConn, upConn, s.tracker.AddDirectUp, s.tracker.AddDirectDown)
}

func isPlainHTTPPrefix(br *bufio.Reader, first byte) bool {
	switch first {
	case 'G', 'H', 'P', 'D', 'O', 'T':
	default:
		return false
	}
	hdr, err := br.Peek(4)
	if err != nil {
		return false
	}
	switch string(hdr) {
	case "GET ", "HEAD", "POST", "PUT ", "DELE", "OPTI", "PATC", "TRAC":
		return true
	default:
		return false
	}
}

func hasTLSGreaseVersion(versions []uint16) bool {
	for _, v := range versions {
		// RFC 8701 GREASE values: 0x0a0a, 0x1a1a, ..., 0xfafa
		if (v&0x0f0f) == 0x0a0a && (v>>8) == (v&0xff) {
			return true
		}
	}
	return false
}

func formatTLSVersion(v uint16) string {
	switch v {
	case tls.VersionTLS13:
		return "1.3"
	case tls.VersionTLS12:
		return "1.2"
	case tls.VersionTLS11:
		return "1.1"
	case tls.VersionTLS10:
		return "1.0"
	default:
		return fmt.Sprintf("0x%04x", v)
	}
}

// tlsHandshakeObserver 捕获单个 MITM 连接的 TLS 握手错误（精准输出目标主机、SNI、TLS 版本与 ALPN），
// 纳入直连规则管理：开启直连透传时，TLS 1.2 降级仍不兼容或证书锁定客户端自动切入直连透传；关闭直连透传时绝不走直连。
type tlsHandshakeObserver struct {
	srv             *Server
	origHost        string
	origPort        int
	onLogged        func()
	getHelloSummary func() (sni string, detail string, used12 bool)
}

func (o *tlsHandshakeObserver) Write(p []byte) (int, error) {
	msg := strings.TrimSpace(string(p))
	if msg == "" {
		return len(p), nil
	}
	lower := strings.ToLower(msg)
	sni, detail, used12 := "", "", false
	if o.getHelloSummary != nil {
		sni, detail, used12 = o.getHelloSummary()
	}
	target := net.JoinHostPort(o.origHost, strconv.Itoa(o.origPort))
	if sni != "" && !strings.EqualFold(sni, o.origHost) {
		target = fmt.Sprintf("%s (SNI:%s)", target, sni)
	}

	if o.onLogged != nil {
		o.onLogged()
	}

	if !strings.Contains(lower, "tls handshake error") {
		o.srv.emitLog("SYS", "warn", "MITM 协议异常 %s (%s): %s", target, detail, msg)
		return len(p), nil
	}

	// 精简错误尾部（兼容代理 127.0.0.1 与 TUN 198.19.x.x 来源）
	errPart := msg
	if idx2 := strings.Index(msg, "from "); idx2 >= 0 {
		rest := msg[idx2:]
		if sp := strings.Index(rest, ": "); sp >= 0 {
			errPart = strings.TrimSpace(rest[sp+2:])
		}
	}

	cfg := o.srv.store.Get()
	campusCfg := cfg
	campusCfg.Mode = config.ModeCampus
	campusRt := router.New(campusCfg)

	// 客户端在握手中途直接断开 (EOF/reset)：常见于 Electron/Node.js 自带证书库应用或证书锁定客户端
	if strings.HasSuffix(lower, ": eof") || strings.Contains(lower, "wsarecv:") || strings.Contains(lower, "connection reset") {
		count := o.srv.recordTLSFailure(o.origHost, "客户端中断TLS("+errPart+")")
		if sni != "" && !strings.EqualFold(sni, o.origHost) {
			o.srv.recordTLSFailure(sni, "客户端中断TLS("+errPart+")")
		}
		if cfg.DirectPassthrough && count >= 2 && !campusRt.ShouldProxy(o.origHost) && o.srv.caMgr.IsInstalledInWindows() {
			reason := "客户端拒连/自带证书库(EOF)"
			added := o.srv.markAutoBypass(o.origHost, reason)
			if sni != "" && !strings.EqualFold(sni, o.origHost) {
				o.srv.markAutoBypass(sni, reason)
			}
			if added {
				o.srv.emitLog("DIRECT", "warn", "TLS 握手多次被客户端中断 %s (%s)，已自动切入直连透传", target, detail)
			}
			return len(p), nil
		}
		o.srv.emitLog("SYS", "warn", "TLS 握手被客户端中断 %s (%s): %s（若为 Electron/Node.js 等客户端不认系统证书，可在控制面板点击「+永久直连」或开启直连规则透传）", target, detail, errPart)
		return len(p), nil
	}

	// 优先策略（不绕过 WebVPN、不扣校园网流量）：
	// 若 TLS 1.3 握手触发 bad record MAC / protocol version，先自动降级到 TLS 1.2 继续走 WebVPN！
	if !used12 && (strings.Contains(lower, "bad record mac") || strings.Contains(lower, "protocol version") || strings.Contains(lower, "handshake failure")) {
		added := o.srv.markForceTLS12(o.origHost)
		if sni != "" && !strings.EqualFold(sni, o.origHost) {
			o.srv.markForceTLS12(sni)
		}
		if added {
			o.srv.emitLog("SYS", "warn", "TLS1.3 握手不兼容 %s (%s): %s -> 已自动降级为 TLS1.2 继续走 WebVPN（客户端重连即生效）", target, detail, errPart)
			return len(p), nil
		}
	}

	reason := ""
	switch {
	case strings.Contains(lower, "bad record mac"):
		reason = "非标TLS(bad record MAC)"
	case strings.Contains(lower, "first record does not look like") || strings.Contains(lower, "client sent an http request"):
		reason = "非TLS协议"
	case strings.Contains(lower, "handshake failure") || strings.Contains(lower, "no cipher suite") || strings.Contains(lower, "protocol version") || strings.Contains(lower, "unsupported protocol") || strings.Contains(lower, "record overflow") || strings.Contains(lower, "oversized record"):
		reason = "TLS握手不兼容"
	case strings.Contains(lower, "unknown certificate") || strings.Contains(lower, "bad certificate") || strings.Contains(lower, "unknown ca"):
		if !campusRt.ShouldProxy(o.origHost) && o.srv.caMgr.IsInstalledInWindows() {
			reason = "证书锁定(SSL Pinning)"
		}
	}

	failLabel := reason
	if failLabel == "" {
		failLabel = errPart
	}
	o.srv.recordTLSFailure(o.origHost, failLabel)
	if sni != "" && !strings.EqualFold(sni, o.origHost) {
		o.srv.recordTLSFailure(sni, failLabel)
	}

	if reason != "" && cfg.DirectPassthrough && !campusRt.ShouldProxy(o.origHost) {
		added := o.srv.markAutoBypass(o.origHost, reason)
		if sni != "" && !strings.EqualFold(sni, o.origHost) {
			o.srv.markAutoBypass(sni, reason)
		}
		if added {
			o.srv.emitLog("DIRECT", "warn", "TLS 不兼容 %s [%s %s]，已自动切换直连透传", target, reason, detail)
		}
		return len(p), nil
	}

	if detail != "" {
		o.srv.emitLog("SYS", "warn", "TLS 握手失败 %s (%s): %s", target, detail, errPart)
	} else {
		o.srv.emitLog("SYS", "warn", "TLS 握手失败 %s: %s", target, errPart)
	}
	return len(p), nil
}

// ---- WebVPN 转发核心（支持普通 HTTP/HTTPS、大文件流式、IDM 206 Range 与 WebSocket 101） ----

const maxSSOLoginCheckBytes = 512 * 1024

func (s *Server) prepareSSORequest(r *http.Request, origHost string, isLocal bool) (ssoActive bool, ssoCheckLogin bool, ssoMgr *sso.Manager) {
	ssoMgr = s.getSSOManager()
	if ssoMgr == nil {
		return false, false, nil
	}
	isBypass := ssoMgr.IsBypassRequest(r.Header, isLocal)
	r.Header.Del(sso.BypassHeaderName)
	if isBypass || !ssoMgr.MatchesHost(origHost) || (!isLocal && !ssoMgr.AllowLAN()) {
		return false, false, ssoMgr
	}
	if ssoMgr.IsLogoutPath(r.URL.Path) {
		sec := ssoMgr.MarkBrowserLogout()
		s.emitLog("SSO", "info", "检测到 %s%s 登出请求，已放行并暂停自动注入 %ds", origHost, r.URL.Path, sec)
		return false, false, ssoMgr
	}
	if !ssoMgr.ShouldInject(origHost, isLocal) {
		return false, false, ssoMgr
	}
	checkLogin := r.Method == http.MethodGet && ssoMgr.IsLoginPath(r.URL.Path)
	if !ssoMgr.HasCookies() && checkLogin {
		ssoMgr.TriggerReloginAndWait(6 * time.Second)
	}
	return true, checkLogin, ssoMgr
}

func (s *Server) buildWebVPNRequest(r *http.Request, cfg config.Config, webvpnHostPort, twfid string, ssoMgr *sso.Manager, ssoInject bool, ssoCheckLogin bool, tapMatched bool) (*http.Request, error) {
	// TCP 连接目标固定为 webvpn.stu.edu.cn:8118，真正泛域名放在 req.Host 头，
	// 彻底消灭 >63 字符 DNS 标签崩溃并跳过泛域名 DNS 查询！
	outURL := &url.URL{
		Scheme: "http",
		Host:   fmt.Sprintf("%s:%d", cfg.BaseDomain, cfg.WebVPNPort),
		Path:   r.URL.Path,
	}
	if r.URL.RawPath != "" {
		outURL.RawPath = r.URL.RawPath
	}
	outURL.RawQuery = r.URL.RawQuery
	if outURL.Path == "" {
		outURL.Path = "/"
	}

	var reqBody io.Reader = r.Body
	if r.Body != nil {
		reqBody = &countingReader{r: r.Body, onRead: s.tracker.AddProxyUp}
	}

	outReq, err := http.NewRequestWithContext(r.Context(), r.Method, outURL.String(), reqBody)
	if err != nil {
		return nil, err
	}
	outReq.ContentLength = r.ContentLength
	outReq.Host = webvpnHostPort

	copyRequestHeaders(outReq.Header, r.Header)
	outReq.Header.Del(sso.BypassHeaderName)
	// 改写 Referer 与 Origin
	for _, hdr := range []string{"Referer", "Origin"} {
		if v := outReq.Header.Get(hdr); v != "" {
			lower := strings.ToLower(v)
			if strings.HasPrefix(lower, "http://") || strings.HasPrefix(lower, "https://") {
				outReq.Header.Set(hdr, rewriter.EncodeURL(v, cfg.BaseDomain, cfg.WebVPNPort))
			}
		}
	}
	// 规范合并多条 Cookie，按需注入 SSO Cookie 与 TWFID（保留两者共存）
	cookieHeaders := r.Header.Values("Cookie")
	if ssoInject && ssoMgr != nil && ssoMgr.HasCookies() {
		merged := ssoMgr.InjectCookies(cookieHeaders)
		outReq.Header.Set("Cookie", rewriter.InjectTWFIDCookie([]string{merged}, twfid))
	} else {
		outReq.Header.Set("Cookie", rewriter.InjectTWFIDCookie(cookieHeaders, twfid))
	}
	// 避免上游返回 br/zstd 导致 HTML/JS 无法解压修复、无法检测 CAS 登录表单或无法解压 Tap 响应（保留 gzip/deflate）
	if ae := outReq.Header.Get("Accept-Encoding"); ae != "" {
		outReq.Header.Set("Accept-Encoding", filterAcceptEncoding(ae))
	} else if ssoCheckLogin || tapMatched {
		outReq.Header.Set("Accept-Encoding", "gzip, deflate")
	}
	return outReq, nil
}

// tapCaptureBuffer records streamed response bytes up to limit without
// blocking forwarding or growing unbounded under large downloads.
type tapCaptureBuffer struct {
	buf      bytes.Buffer
	limit    int64
	overflow bool
}

func newTapCaptureBuffer(limit int64) *tapCaptureBuffer {
	if limit <= 0 {
		return nil
	}
	return &tapCaptureBuffer{limit: limit}
}

func (b *tapCaptureBuffer) WriteBytes(p []byte) {
	if b == nil || b.overflow || len(p) == 0 {
		return
	}
	if int64(b.buf.Len())+int64(len(p)) > b.limit {
		b.overflow = true
		b.buf.Reset()
		return
	}
	_, _ = b.buf.Write(p)
}

func (b *tapCaptureBuffer) Bytes() ([]byte, bool) {
	if b == nil || b.overflow || b.buf.Len() == 0 {
		return nil, false
	}
	return b.buf.Bytes(), true
}

func (s *Server) matchTapRequest(host string, port int, method, urlPath string, isLocal bool) []tap.MatchedRule {
	m := s.getTapManager()
	if m == nil {
		return nil
	}
	return m.MatchRequest(host, port, method, urlPath, isLocal)
}

func (s *Server) filterTapResponse(matches []tap.MatchedRule, statusCode int, contentType string) ([]tap.MatchedRule, int64) {
	m := s.getTapManager()
	if m == nil || len(matches) == 0 {
		return nil, 0
	}
	return m.FilterResponseRules(matches, statusCode, contentType)
}

func (s *Server) dispatchTap(r *http.Request, scheme, host string, port int, resp *http.Response, rules []tap.MatchedRule, capBuf *tapCaptureBuffer) {
	m := s.getTapManager()
	if m == nil || len(rules) == 0 || capBuf == nil {
		return
	}
	raw, ok := capBuf.Bytes()
	if !ok {
		return
	}
	hostPort := host
	if !rewriter.IsDefaultPort(scheme, port) {
		hostPort = net.JoinHostPort(host, strconv.Itoa(port))
	}
	meta := tap.EventMeta{
		Method:      r.Method,
		Scheme:      scheme,
		Host:        host,
		Port:        port,
		Path:        r.URL.Path,
		Query:       r.URL.RawQuery,
		URL:         scheme + "://" + hostPort + r.URL.RequestURI(),
		StatusCode:  resp.StatusCode,
		ContentType: resp.Header.Get("Content-Type"),
	}
	enc := strings.ToLower(strings.TrimSpace(resp.Header.Get("Content-Encoding")))
	m.DispatchAsync(meta, raw, enc, rules, maybeDecompress)
}

const maxReplayBodyBytes = 256 * 1024

func prepareReplayableBody(r *http.Request) ([]byte, bool) {
	if r.Body == nil || r.Body == http.NoBody {
		return nil, true
	}
	if r.ContentLength > maxReplayBodyBytes {
		return nil, false
	}
	buf, err := io.ReadAll(io.LimitReader(r.Body, maxReplayBodyBytes+1))
	if err != nil {
		return nil, false
	}
	if len(buf) > maxReplayBodyBytes {
		origBody := r.Body
		r.Body = struct {
			io.Reader
			io.Closer
		}{
			Reader: io.MultiReader(bytes.NewReader(buf), origBody),
			Closer: origBody,
		}
		return nil, false
	}
	_ = r.Body.Close()
	r.Body = io.NopCloser(bytes.NewReader(buf))
	r.ContentLength = int64(len(buf))
	return buf, true
}

func (s *Server) forwardViaWebVPN(w http.ResponseWriter, r *http.Request, cfg config.Config, origScheme, origHost string, origPort int) {
	s.forwardViaWebVPNWithClient(w, r, cfg, origScheme, origHost, origPort, true)
}

func (s *Server) forwardViaWebVPNWithClient(w http.ResponseWriter, r *http.Request, cfg config.Config, origScheme, origHost string, origPort int, isLocal bool) {
	startedAt := time.Now()
	dispURL := shortDisplayURL(origScheme, origHost, origPort, r.URL)

	twfid := s.store.ReloadTWFID(false)
	if twfid == "" {
		if refreshed, ok := s.authMgr.TriggerAutoReloginAndWait(6 * time.Second); ok && refreshed != "" {
			twfid = refreshed
		}
	}
	if twfid == "" {
		s.emitLog("WEBVPN", "warn", "%s %s << 503 (未配置 TWFID)", r.Method, dispURL)
		detail := "主程序 Touda WiFi 自动登录尚未就绪或未配置 WebVPN 账号/密钥。请在 Touda WiFi 设置中填写 WebVPN 账号与 TOTP 密钥，或在控制面板手动更新 TWFID。"
		if !s.authMgr.HasReloginHook() {
			detail = "当前未配置 TWFID（独立运行模式）。请先打开学校 WebVPN 登录并复制 Cookie 中的 TWFID，前往本地控制面板填入；或在启动时通过 --twfid / WEBVPN_TWFID 传入。"
		}
		s.writeNoticePage(w, cfg, http.StatusServiceUnavailable,
			"未配置 STU WebVPN TWFID",
			detail)
		return
	}

	isWS := strings.EqualFold(r.Header.Get("Upgrade"), "websocket")
	s.proxiedCount.Add(1)
	if isWS {
		s.wsCount.Add(1)
		s.handleWebSocketViaWebVPN(w, r, cfg, origScheme, origHost, origPort, twfid)
		return
	}

	ssoActive, ssoCheckLogin, ssoMgr := s.prepareSSORequest(r, origHost, isLocal)
	tapReqMatches := s.matchTapRequest(origHost, origPort, r.Method, r.URL.Path, isLocal)

	campusCfg := cfg
	campusCfg.Mode = config.ModeCampus
	campusRt := router.New(campusCfg)
	canFallbackDirect := cfg.DirectPassthrough && !campusRt.ShouldProxy(origHost)

	var replayBody []byte
	canReplay := false
	if canFallbackDirect {
		replayBody, canReplay = prepareReplayableBody(r)
	}

	webvpnHost := rewriter.EncodeHost(origHost, origScheme, origPort, cfg.BaseDomain)
	webvpnHostPort := fmt.Sprintf("%s:%d", webvpnHost, cfg.WebVPNPort)

	outReq, err := s.buildWebVPNRequest(r, cfg, webvpnHostPort, twfid, ssoMgr, ssoActive, ssoCheckLogin, len(tapReqMatches) > 0)
	if err != nil {
		http.Error(w, "Build upstream request failed: "+err.Error(), http.StatusBadGateway)
		return
	}
	if ssoActive && ssoMgr != nil && ssoMgr.HasCookies() {
		ssoMgr.RecordInject()
		if ssoCheckLogin {
			s.emitLog("SSO", "info", "已通过 WebVPN 向 %s 注入 SSO 会话 Cookie", dispURL)
		}
	}

	tr := s.selectWebVPNTransport(cfg, canFallbackDirect)
	resp, err := tr.RoundTrip(outReq)
	failReason := ""
	if err != nil && r.Context().Err() == nil {
		failReason = err.Error()
	} else if err == nil && resp.StatusCode >= 502 && strings.Contains(strings.ToLower(resp.Header.Get("Server")), "sangine") {
		failReason = fmt.Sprintf("HTTP %d (Sangine)", resp.StatusCode)
	}
	if failReason != "" && canFallbackDirect {
		added := s.markAutoBypass(origHost, "WebVPN网关超时/不可达")
		if canReplay {
			if resp != nil && resp.Body != nil {
				_ = resp.Body.Close()
			}
			replayReq := r.Clone(r.Context())
			if replayBody != nil {
				replayReq.Body = io.NopCloser(bytes.NewReader(replayBody))
				replayReq.ContentLength = int64(len(replayBody))
			}
			suffix := ""
			if added {
				suffix = " [后续直连30m]"
			}
			s.emitLog("DIRECT", "warn", "%s %s -> WebVPN 网关失败 (%s)，自动切入直连并重放%s", r.Method, dispURL, failReason, suffix)
			s.directCount.Add(1)
			s.forwardDirectWithClient(w, replayReq, origScheme, origHost, origPort, isLocal)
			return
		}
	}
	if err != nil {
		s.emitLog("WEBVPN", "err", "%s %s -> 网关失败: %v", r.Method, dispURL, err)
		http.Error(w, "STU WebVPN upstream error: "+err.Error(), http.StatusBadGateway)
		return
	}

	// 1. 检测深信服会话过期 302 登录跳转：尝试联动主程序静默重登并无感重试一次
	loc := resp.Header.Get("Location")
	srvHdr := resp.Header.Get("Server")
	if rewriter.IsWebVPNLoginRedirect(resp.StatusCode, loc, srvHdr, cfg.BaseDomain) {
		s.expiredCount.Add(1)
		if s.authMgr.HasReloginHook() {
			s.emitLog("AUTH", "warn", "%s %s << %d (TWFID 已过期，尝试联动主程序自动刷新)", r.Method, dispURL, resp.StatusCode)
		} else {
			s.emitLog("AUTH", "warn", "%s %s << %d (TWFID 已过期，请在控制面板更新)", r.Method, dispURL, resp.StatusCode)
		}
		s.authMgr.MarkExpired()
		canRetry := r.Method == http.MethodGet || r.Method == http.MethodHead || r.ContentLength == 0
		if newTWFID, ok := s.authMgr.TriggerAutoReloginAndWait(6 * time.Second); ok && newTWFID != "" && canRetry {
			twfid = newTWFID
			if retryReq, rerr := s.buildWebVPNRequest(r, cfg, webvpnHostPort, newTWFID, ssoMgr, ssoActive, ssoCheckLogin, len(tapReqMatches) > 0); rerr == nil {
				if retryResp, rerr2 := tr.RoundTrip(retryReq); rerr2 == nil {
					resp.Body.Close()
					resp = retryResp
					loc = resp.Header.Get("Location")
					srvHdr = resp.Header.Get("Server")
				}
			}
		}
		if rewriter.IsWebVPNLoginRedirect(resp.StatusCode, loc, srvHdr, cfg.BaseDomain) {
			defer resp.Body.Close()
			if strings.Contains(strings.ToLower(r.Header.Get("Accept")), "text/html") {
				detail := "已尝试联动主程序 Touda WiFi 自动重登但尚未拿到新 TWFID。请检查 Touda WiFi 设置中的 WebVPN 账号/TOTP 密钥后刷新页面重试。"
				if !s.authMgr.HasReloginHook() {
					detail = "当前 TWFID 会话已过期（独立运行模式）。请重新登录学校 WebVPN 获取新的 TWFID，在本地控制面板更新后刷新页面重试。"
				}
				s.writeNoticePage(w, cfg, http.StatusServiceUnavailable,
					"STU WebVPN 会话 (TWFID) 已过期",
					detail)
				return
			}
			copyResponseHeaders(w.Header(), resp.Header, cfg.BaseDomain, cfg.WebVPNPort)
			if ssoActive && ssoMgr != nil {
				ssoMgr.FilterResponseSetCookies(w.Header())
			}
			w.Header().Set("X-STU-WebVPN-Error", "TWFID-Expired")
			w.WriteHeader(resp.StatusCode)
			_, _ = io.Copy(w, resp.Body)
			return
		}
	}
	s.authMgr.MarkAlive()

	// 1.5 检测 CAS 登录表单 (form#fm1)：若 SSO Cookie 失效，回调附属插件静默重登并无感重试一次
	var prefetchedRaw []byte
	prefetchedHitLimit := false
	if ssoActive && ssoCheckLogin && ssoMgr != nil && resp.StatusCode == http.StatusOK && resp.ContentLength <= maxSSOLoginCheckBytes {
		ctCheck := strings.ToLower(resp.Header.Get("Content-Type"))
		if ctCheck == "" || strings.Contains(ctCheck, "text/html") || strings.Contains(ctCheck, "application/xhtml") {
			rawBuf, readErr := io.ReadAll(io.LimitReader(resp.Body, maxSSOLoginCheckBytes+1))
			if readErr == nil {
				if len(rawBuf) > maxSSOLoginCheckBytes {
					prefetchedRaw = rawBuf
					prefetchedHitLimit = true
				} else {
					encCheck := strings.ToLower(strings.TrimSpace(resp.Header.Get("Content-Encoding")))
					decCheck, decOK := maybeDecompress(rawBuf, encCheck)
					if decOK && ssoMgr.IsCASLoginForm(resp.StatusCode, ctCheck, decCheck) {
						s.emitLog("SSO", "warn", "%s << 命中 CAS 登录表单，尝试静默重登并重试", dispURL)
						ssoMgr.MarkExpired()
						if ssoMgr.TriggerReloginAndWait(6 * time.Second) {
							if retryReq, rerr := s.buildWebVPNRequest(r, cfg, webvpnHostPort, twfid, ssoMgr, true, true, len(tapReqMatches) > 0); rerr == nil {
								if retryResp, rerr2 := tr.RoundTrip(retryReq); rerr2 == nil {
									_ = resp.Body.Close()
									resp = retryResp
									ssoMgr.RecordInject()
									prefetchedRaw = nil
								} else {
									prefetchedRaw = rawBuf
								}
							} else {
								prefetchedRaw = rawBuf
							}
						} else {
							prefetchedRaw = rawBuf
						}
					} else {
						prefetchedRaw = rawBuf
					}
				}
			}
		}
	}
	defer resp.Body.Close()

	// 2. 还原响应头 (Location / CORS / Set-Cookie)，并剔除受管 SSO Cookie 防止回写浏览器
	copyResponseHeaders(w.Header(), resp.Header, cfg.BaseDomain, cfg.WebVPNPort)
	if ssoActive && ssoMgr != nil {
		ssoMgr.FilterResponseSetCookies(w.Header())
	}

	// 3. 判断是否需要对 HTML / CSS / JS 做内容清理与还原
	tapRespRules, tapMaxBytes := s.filterTapResponse(tapReqMatches, resp.StatusCode, resp.Header.Get("Content-Type"))
	var tapBuf *tapCaptureBuffer
	if len(tapRespRules) > 0 {
		tapBuf = newTapCaptureBuffer(tapMaxBytes)
	}
	ctype := strings.ToLower(resp.Header.Get("Content-Type"))
	isHTML := strings.Contains(ctype, "text/html") || strings.Contains(ctype, "application/xhtml")
	isJS := strings.Contains(ctype, "javascript") || strings.Contains(ctype, "ecmascript")
	isCSS := strings.Contains(ctype, "text/css")
	needsBodyRewrite := !prefetchedHitLimit &&
		resp.StatusCode != http.StatusPartialContent &&
		resp.StatusCode != http.StatusNoContent &&
		resp.StatusCode != http.StatusNotModified &&
		((isHTML && cfg.RewriteHTML) || ((isJS || isCSS) && cfg.RewriteCSSJS)) &&
		(resp.ContentLength <= maxRewriteBodyBytes)

	if !needsBodyRewrite {
		if prefetchedRaw != nil {
			tapBuf.WriteBytes(prefetchedRaw)
			s.tracker.AddProxyDown(int64(len(prefetchedRaw)))
			w.WriteHeader(resp.StatusCode)
			_, _ = w.Write(prefetchedRaw)
			more := int64(0)
			if prefetchedHitLimit {
				more = s.streamBody(w, resp.Body, false, s.tracker.AddProxyDown, tapBuf.WriteBytes)
			}
			s.dispatchTap(r, origScheme, origHost, origPort, resp, tapRespRules, tapBuf)
			s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms)",
				r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(prefetchedRaw))+more), time.Since(startedAt).Milliseconds())
			return
		}
		// 对 4xx/5xx 的极小 JSON 响应（<=512B）抓取错误摘要输出到日志窗，便于快速排障，不影响大流量流式转发
		if resp.StatusCode >= 400 && strings.Contains(ctype, "json") && resp.ContentLength >= 0 && resp.ContentLength <= 512 {
			errRaw, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
			tapBuf.WriteBytes(errRaw)
			s.tracker.AddProxyDown(int64(len(errRaw)))
			w.WriteHeader(resp.StatusCode)
			_, _ = w.Write(errRaw)
			s.dispatchTap(r, origScheme, origHost, origPort, resp, tapRespRules, tapBuf)
			snippet := errRaw
			if dec, ok := maybeDecompress(errRaw, strings.ToLower(strings.TrimSpace(resp.Header.Get("Content-Encoding")))); ok {
				snippet = dec
			}
			msg := strings.TrimSpace(string(snippet))
			if len(msg) > 180 {
				msg = msg[:180] + "..."
			}
			s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms) %s",
				r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(errRaw))), time.Since(startedAt).Milliseconds(), msg)
			return
		}
		// 零缓冲流式透传（视频/HTTP-FLV 直播流、chunked 响应、图片、JSON API、IDM 206 Range、大文件、SSE）
		w.WriteHeader(resp.StatusCode)
		flushStream := strings.Contains(ctype, "text/event-stream") ||
			resp.ContentLength < 0 ||
			strings.Contains(ctype, "video/x-flv") ||
			strings.Contains(ctype, "octet-stream")
		nBytes := s.streamBody(w, resp.Body, flushStream, s.tracker.AddProxyDown, tapBuf.WriteBytes)
		s.dispatchTap(r, origScheme, origHost, origPort, resp, tapRespRules, tapBuf)
		s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms)",
			r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(nBytes), time.Since(startedAt).Milliseconds())
		return
	}

	// 读取待改写正文（上限 5MB，超出则回退流式，避免爆内存）
	var rawBytes []byte
	if prefetchedRaw != nil {
		rawBytes = prefetchedRaw
		err = nil
	} else {
		rawBytes, err = io.ReadAll(io.LimitReader(resp.Body, maxRewriteBodyBytes+1))
	}
	if err != nil {
		w.WriteHeader(resp.StatusCode)
		return
	}
	s.tracker.AddProxyDown(int64(len(rawBytes)))
	tapBuf.WriteBytes(rawBytes)
	if len(rawBytes) > maxRewriteBodyBytes {
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(rawBytes)
		more := s.streamBody(w, resp.Body, false, s.tracker.AddProxyDown, tapBuf.WriteBytes)
		s.dispatchTap(r, origScheme, origHost, origPort, resp, tapRespRules, tapBuf)
		s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms)",
			r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(rawBytes))+more), time.Since(startedAt).Milliseconds())
		return
	}
	s.dispatchTap(r, origScheme, origHost, origPort, resp, tapRespRules, tapBuf)

	// 按需解压 gzip/deflate 进行轻量级检测与清理
	enc := strings.ToLower(strings.TrimSpace(resp.Header.Get("Content-Encoding")))
	decoded, decodedOK := maybeDecompress(rawBytes, enc)
	if !decodedOK {
		w.Header().Set("Content-Length", strconv.Itoa(len(rawBytes)))
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(rawBytes)
		s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms)",
			r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(rawBytes))), time.Since(startedAt).Milliseconds())
		return
	}

	baseBytes := []byte(strings.ToLower(cfg.BaseDomain))
	lowerDec := bytes.ToLower(decoded)
	needsTouch := bytes.Contains(decoded, []byte("/sf-webproxy/")) ||
		bytes.Contains(lowerDec, baseBytes) ||
		(isJS && (bytes.Contains(decoded, []byte("proxyLoc")) ||
			bytes.Contains(decoded, []byte("proxyLocation")) ||
			bytes.Contains(decoded, []byte("proxyTargetWindow")) ||
			bytes.Contains(decoded, []byte("proxyDomain")) ||
			bytes.Contains(decoded, []byte("proxyUrl")) ||
			bytes.Contains(decoded, []byte("<!DOCTYPE html><html>"))))

	if !needsTouch {
		// 无需修改正文，原样返回压缩字节，省去二次压缩开销
		w.Header().Set("Content-Length", strconv.Itoa(len(rawBytes)))
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(rawBytes)
		s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms)",
			r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(rawBytes))), time.Since(startedAt).Milliseconds())
		return
	}

	text := string(decoded)
	var newText string
	switch {
	case isHTML:
		newText = rewriter.CleanHTMLResponse(text, cfg.BaseDomain, cfg.WebVPNPort)
	case isJS:
		newText = rewriter.CleanJSResponse(text, cfg.BaseDomain, cfg.WebVPNPort)
	default:
		newText = rewriter.DecodeURLsInText(text, cfg.BaseDomain, cfg.WebVPNPort)
	}

	outBytes := []byte(newText)
	w.Header().Del("Content-Encoding")
	w.Header().Del("Transfer-Encoding")
	w.Header().Set("Content-Length", strconv.Itoa(len(outBytes)))
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(outBytes)
	s.emitLog("WEBVPN", statusLevel(resp.StatusCode), "%s %s << %d (%s, %dms) [已净化]",
		r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(outBytes))), time.Since(startedAt).Milliseconds())
}

// ---- WebSocket (ws:// & wss://) 经由 WebVPN :8118 透传 ----

func (s *Server) handleWebSocketViaWebVPN(w http.ResponseWriter, r *http.Request, cfg config.Config, origScheme, origHost string, origPort int, twfid string) {
	wsScheme := "ws"
	if origScheme == "https" || origScheme == "wss" {
		wsScheme = "wss"
	}
	dispWS := shortDisplayURL(wsScheme, origHost, origPort, r.URL)

	hj, ok := w.(http.Hijacker)
	if !ok {
		s.emitLog("WS", "err", "%s %s -> Hijack 不支持 (可能协商了 HTTP/2)", strings.ToUpper(wsScheme), dispWS)
		http.Error(w, "WebSocket hijack unsupported", http.StatusInternalServerError)
		return
	}

	webvpnHost := rewriter.EncodeHost(origHost, wsScheme, origPort, cfg.BaseDomain)
	webvpnHostPort := fmt.Sprintf("%s:%d", webvpnHost, cfg.WebVPNPort)
	gatewayAddr := fmt.Sprintf("%s:%d", cfg.BaseDomain, cfg.WebVPNPort)

	upConn, err := s.dialWebVPNRaw(r.Context(), cfg, gatewayAddr)
	if err != nil {
		s.emitLog("WS", "err", "%s %s -> 连接 WebVPN 失败: %v", strings.ToUpper(wsScheme), dispWS, err)
		http.Error(w, "WebSocket dial WebVPN failed: "+err.Error(), http.StatusBadGateway)
		return
	}

	reqPath := r.URL.RequestURI()
	if reqPath == "" {
		reqPath = "/"
	}
	var reqBuf bytes.Buffer
	fmt.Fprintf(&reqBuf, "%s %s HTTP/1.1\r\n", r.Method, reqPath)
	fmt.Fprintf(&reqBuf, "Host: %s\r\n", webvpnHostPort)
	for k, vals := range r.Header {
		kl := strings.ToLower(k)
		if kl == "host" || kl == "cookie" || kl == "proxy-connection" || strings.EqualFold(k, sso.BypassHeaderName) {
			continue
		}
		for _, v := range vals {
			if (kl == "origin" || kl == "referer") && (strings.HasPrefix(strings.ToLower(v), "http://") || strings.HasPrefix(strings.ToLower(v), "https://")) {
				v = rewriter.EncodeURL(v, cfg.BaseDomain, cfg.WebVPNPort)
			}
			fmt.Fprintf(&reqBuf, "%s: %s\r\n", k, v)
		}
	}
	fmt.Fprintf(&reqBuf, "Cookie: %s\r\n\r\n", rewriter.InjectTWFIDCookie(r.Header.Values("Cookie"), twfid))

	if _, err := upConn.Write(reqBuf.Bytes()); err != nil {
		upConn.Close()
		s.emitLog("WS", "err", "%s %s -> 写入握手失败: %v", strings.ToUpper(wsScheme), dispWS, err)
		http.Error(w, "WebSocket write failed: "+err.Error(), http.StatusBadGateway)
		return
	}

	upReader := bufio.NewReader(upConn)
	resp, err := http.ReadResponse(upReader, r)
	if err != nil {
		upConn.Close()
		s.emitLog("WS", "err", "%s %s -> 读取握手响应失败: %v", strings.ToUpper(wsScheme), dispWS, err)
		http.Error(w, "WebSocket handshake read failed: "+err.Error(), http.StatusBadGateway)
		return
	}

	if resp.StatusCode != http.StatusSwitchingProtocols {
		defer resp.Body.Close()
		s.emitLog("WS", "warn", "%s %s << %d", strings.ToUpper(wsScheme), shortDisplayURL(wsScheme, origHost, origPort, r.URL), resp.StatusCode)
		copyResponseHeaders(w.Header(), resp.Header, cfg.BaseDomain, cfg.WebVPNPort)
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, resp.Body)
		upConn.Close()
		return
	}
	s.emitLog("WS", "ok", "%s %s << 101 Switching Protocols", strings.ToUpper(wsScheme), shortDisplayURL(wsScheme, origHost, origPort, r.URL))

	clientConn, clientRW, err := hj.Hijack()
	if err != nil {
		upConn.Close()
		return
	}

	var respBuf bytes.Buffer
	statusLine := strings.TrimSpace(resp.Status)
	if statusLine == "" {
		statusLine = fmt.Sprintf("%d %s", resp.StatusCode, http.StatusText(resp.StatusCode))
	}
	fmt.Fprintf(&respBuf, "HTTP/1.1 %s\r\n", statusLine)
	for k, vals := range resp.Header {
		for _, v := range vals {
			if strings.EqualFold(k, "Set-Cookie") {
				v = rewriter.RewriteSetCookieHeader(v, cfg.BaseDomain)
			}
			fmt.Fprintf(&respBuf, "%s: %s\r\n", k, v)
		}
	}
	respBuf.WriteString("\r\n")
	if _, err := clientConn.Write(respBuf.Bytes()); err != nil {
		clientConn.Close()
		upConn.Close()
		return
	}

	s.pipeBidirectional(wrapBufferedConn(clientConn, clientRW.Reader), wrapBufferedConn(upConn, upReader), s.tracker.AddProxyUp, s.tracker.AddProxyDown)
}

// ---- 直连普通 HTTP/HTTPS 请求转发（绝不经过上游 Clash，杜绝回环） ----

func (s *Server) forwardDirectHTTP(w http.ResponseWriter, r *http.Request, host string, port int) {
	s.forwardDirectWithClient(w, r, "http", host, port, true)
}

func (s *Server) forwardDirectHTTPS(w http.ResponseWriter, r *http.Request, host string, port int) {
	s.forwardDirectWithClient(w, r, "https", host, port, true)
}

func (s *Server) forwardDirect(w http.ResponseWriter, r *http.Request, scheme, host string, port int) {
	s.forwardDirectWithClient(w, r, scheme, host, port, true)
}

func (s *Server) buildDirectRequest(r *http.Request, scheme, host string, port int, ssoMgr *sso.Manager, ssoInject bool, ssoCheckLogin bool, tapMatched bool) (*http.Request, error) {
	u := *r.URL
	u.Scheme = scheme
	if rewriter.IsDefaultPort(scheme, port) {
		u.Host = host
	} else {
		u.Host = net.JoinHostPort(host, strconv.Itoa(port))
	}
	var reqBody io.Reader = r.Body
	if r.Body != nil {
		reqBody = &countingReader{r: r.Body, onRead: s.tracker.AddDirectUp}
	}
	outReq, err := http.NewRequestWithContext(r.Context(), r.Method, u.String(), reqBody)
	if err != nil {
		return nil, err
	}
	outReq.ContentLength = r.ContentLength
	copyRequestHeaders(outReq.Header, r.Header)
	outReq.Header.Del(sso.BypassHeaderName)
	cookies := r.Header.Values("Cookie")
	if ssoInject && ssoMgr != nil && ssoMgr.HasCookies() {
		outReq.Header.Set("Cookie", ssoMgr.InjectCookies(cookies))
	} else if len(cookies) > 0 {
		outReq.Header.Set("Cookie", strings.Join(cookies, "; "))
	}
	if ssoCheckLogin || tapMatched {
		if ae := outReq.Header.Get("Accept-Encoding"); ae != "" {
			outReq.Header.Set("Accept-Encoding", filterAcceptEncoding(ae))
		} else {
			outReq.Header.Set("Accept-Encoding", "gzip, deflate")
		}
	}
	return outReq, nil
}

func (s *Server) forwardDirectWithClient(w http.ResponseWriter, r *http.Request, scheme, host string, port int, isLocal bool) {
	startedAt := time.Now()
	dispURL := shortDisplayURL(scheme, host, port, r.URL)
	ssoActive, ssoCheckLogin, ssoMgr := s.prepareSSORequest(r, host, isLocal)
	tapReqMatches := s.matchTapRequest(host, port, r.Method, r.URL.Path, isLocal)

	outReq, err := s.buildDirectRequest(r, scheme, host, port, ssoMgr, ssoActive, ssoCheckLogin, len(tapReqMatches) > 0)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	if ssoActive && ssoMgr != nil && ssoMgr.HasCookies() {
		ssoMgr.RecordInject()
		if ssoCheckLogin {
			s.emitLog("SSO", "info", "已通过直连向 %s 注入 SSO 会话 Cookie", dispURL)
		}
	}
	resp, err := s.directTransport.RoundTrip(outReq)
	if err != nil {
		s.emitLog("DIRECT", "err", "%s %s -> 直连失败: %v", r.Method, dispURL, err)
		http.Error(w, "Direct upstream error: "+err.Error(), http.StatusBadGateway)
		return
	}

	var prefetchedRaw []byte
	prefetchedHitLimit := false
	if ssoActive && ssoCheckLogin && ssoMgr != nil && resp.StatusCode == http.StatusOK && resp.ContentLength <= maxSSOLoginCheckBytes {
		ctCheck := strings.ToLower(resp.Header.Get("Content-Type"))
		if ctCheck == "" || strings.Contains(ctCheck, "text/html") || strings.Contains(ctCheck, "application/xhtml") {
			rawBuf, readErr := io.ReadAll(io.LimitReader(resp.Body, maxSSOLoginCheckBytes+1))
			if readErr == nil {
				if len(rawBuf) > maxSSOLoginCheckBytes {
					prefetchedRaw = rawBuf
					prefetchedHitLimit = true
				} else {
					encCheck := strings.ToLower(strings.TrimSpace(resp.Header.Get("Content-Encoding")))
					decCheck, decOK := maybeDecompress(rawBuf, encCheck)
					if decOK && ssoMgr.IsCASLoginForm(resp.StatusCode, ctCheck, decCheck) {
						s.emitLog("SSO", "warn", "%s << 命中 CAS 登录表单，尝试静默重登并重试", dispURL)
						ssoMgr.MarkExpired()
						if ssoMgr.TriggerReloginAndWait(6 * time.Second) {
							if retryReq, rerr := s.buildDirectRequest(r, scheme, host, port, ssoMgr, true, true, len(tapReqMatches) > 0); rerr == nil {
								if retryResp, rerr2 := s.directTransport.RoundTrip(retryReq); rerr2 == nil {
									_ = resp.Body.Close()
									resp = retryResp
									ssoMgr.RecordInject()
									prefetchedRaw = nil
								} else {
									prefetchedRaw = rawBuf
								}
							} else {
								prefetchedRaw = rawBuf
							}
						} else {
							prefetchedRaw = rawBuf
						}
					} else {
						prefetchedRaw = rawBuf
					}
				}
			}
		}
	}
	defer resp.Body.Close()

	for k, vals := range resp.Header {
		if hopByHopHeaders[http.CanonicalHeaderKey(k)] {
			continue
		}
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}
	if ssoActive && ssoMgr != nil {
		ssoMgr.FilterResponseSetCookies(w.Header())
	}
	tapRespRules, tapMaxBytes := s.filterTapResponse(tapReqMatches, resp.StatusCode, resp.Header.Get("Content-Type"))
	var tapBuf *tapCaptureBuffer
	if len(tapRespRules) > 0 {
		tapBuf = newTapCaptureBuffer(tapMaxBytes)
	}
	if prefetchedRaw != nil {
		tapBuf.WriteBytes(prefetchedRaw)
		s.tracker.AddDirectDown(int64(len(prefetchedRaw)))
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(prefetchedRaw)
		more := int64(0)
		if prefetchedHitLimit {
			more = s.streamBody(w, resp.Body, false, s.tracker.AddDirectDown, tapBuf.WriteBytes)
		}
		s.dispatchTap(r, scheme, host, port, resp, tapRespRules, tapBuf)
		s.emitLog("DIRECT", "info", "%s %s << %d (%s, %dms)",
			r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(int64(len(prefetchedRaw))+more), time.Since(startedAt).Milliseconds())
		return
	}
	w.WriteHeader(resp.StatusCode)
	nBytes := s.streamBody(w, resp.Body, strings.Contains(strings.ToLower(resp.Header.Get("Content-Type")), "text/event-stream"), s.tracker.AddDirectDown, tapBuf.WriteBytes)
	s.dispatchTap(r, scheme, host, port, resp, tapRespRules, tapBuf)
	s.emitLog("DIRECT", "info", "%s %s << %d (%s, %dms)",
		r.Method, dispURL, resp.StatusCode, traffic.FormatBytes(nBytes), time.Since(startedAt).Milliseconds())
}

// ---- 上游拨号器（仅 Clash 模式配置了 upstream_proxy 时通过 HTTP CONNECT 走 Clash） ----

func (s *Server) selectWebVPNTransport(cfg config.Config, fastFallback bool) *http.Transport {
	if !cfg.UseUpstreamProxy || strings.TrimSpace(cfg.UpstreamProxy) == "" {
		if fastFallback && s.webvpnFallbackTr != nil {
			return s.webvpnFallbackTr
		}
		return s.webvpnDirectTr
	}
	upAddr, err := normalizeProxyAddr(cfg.UpstreamProxy)
	if err != nil {
		if fastFallback && s.webvpnFallbackTr != nil {
			return s.webvpnFallbackTr
		}
		return s.webvpnDirectTr
	}

	s.viaMu.Lock()
	defer s.viaMu.Unlock()
	if s.webvpnViaTr != nil && s.viaUpstreamKey == upAddr {
		return s.webvpnViaTr
	}
	s.viaUpstreamKey = upAddr
	s.webvpnViaTr = &http.Transport{
		Proxy: nil,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			return dialViaHTTPConnect(ctx, upAddr, addr)
		},
		ForceAttemptHTTP2:     false,
		DisableCompression:    true,
		MaxIdleConns:          48,
		MaxIdleConnsPerHost:   12,
		IdleConnTimeout:       30 * time.Second,
		ResponseHeaderTimeout: 30 * time.Second,
	}
	return s.webvpnViaTr
}

func (s *Server) dialWebVPNRaw(ctx context.Context, cfg config.Config, gatewayAddr string) (net.Conn, error) {
	if cfg.UseUpstreamProxy && strings.TrimSpace(cfg.UpstreamProxy) != "" {
		if upAddr, err := normalizeProxyAddr(cfg.UpstreamProxy); err == nil {
			return dialViaHTTPConnect(ctx, upAddr, gatewayAddr)
		}
	}
	return s.dialDirect(ctx, "tcp", gatewayAddr)
}

func normalizeProxyAddr(raw string) (string, error) {
	t := strings.TrimSpace(raw)
	if !strings.Contains(t, "://") {
		t = "http://" + t
	}
	u, err := url.Parse(t)
	if err != nil || u.Hostname() == "" {
		return "", fmt.Errorf("invalid upstream proxy: %q", raw)
	}
	port := u.Port()
	if port == "" {
		port = "80"
	}
	return net.JoinHostPort(u.Hostname(), port), nil
}

func dialViaHTTPConnect(ctx context.Context, proxyAddr, targetAddr string) (net.Conn, error) {
	conn, err := (&net.Dialer{Timeout: 12 * time.Second}).DialContext(ctx, "tcp", proxyAddr)
	if err != nil {
		return nil, err
	}
	_ = conn.SetDeadline(time.Now().Add(12 * time.Second))
	req := fmt.Sprintf("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n", targetAddr, targetAddr)
	if _, err := conn.Write([]byte(req)); err != nil {
		conn.Close()
		return nil, err
	}
	br := bufio.NewReader(conn)
	statusLine, err := br.ReadString('\n')
	if err != nil || !strings.Contains(statusLine, " 200") {
		conn.Close()
		return nil, fmt.Errorf("upstream proxy CONNECT %s failed: %s (%v)", targetAddr, strings.TrimSpace(statusLine), err)
	}
	for {
		line, err := br.ReadString('\n')
		if err != nil {
			conn.Close()
			return nil, err
		}
		if line == "\r\n" || line == "\n" {
			break
		}
	}
	_ = conn.SetDeadline(time.Time{})
	return wrapBufferedConn(conn, br), nil
}

// ---- 工具函数 ----

var (
	proxyStreamBufPool = sync.Pool{
		New: func() any {
			b := make([]byte, 32*1024)
			return &b
		},
	}
	proxyCopyBufPool = sync.Pool{
		New: func() any {
			b := make([]byte, 16*1024)
			return &b
		},
	}
)

func (s *Server) streamBody(w http.ResponseWriter, body io.Reader, flushEveryChunk bool, onDown func(int64), onChunk ...func([]byte)) int64 {
	flusher, canFlush := w.(http.Flusher)
	bp := proxyStreamBufPool.Get().(*[]byte)
	defer proxyStreamBufPool.Put(bp)
	buf := *bp
	var chunkHook func([]byte)
	if len(onChunk) > 0 {
		chunkHook = onChunk[0]
	}
	var total int64
	for {
		n, err := body.Read(buf)
		if n > 0 {
			total += int64(n)
			if onDown != nil {
				onDown(int64(n))
			}
			if chunkHook != nil {
				chunkHook(buf[:n])
			}
			if _, werr := w.Write(buf[:n]); werr != nil {
				return total
			}
			if flushEveryChunk && canFlush {
				flusher.Flush()
			}
		}
		if err != nil {
			return total
		}
	}
}

func (s *Server) pipeBidirectional(client, upstream net.Conn, onUp, onDown func(int64)) {
	const halfCloseGrace = 15 * time.Second
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		bp := proxyCopyBufPool.Get().(*[]byte)
		_, _ = traffic.CopyWithCount(upstream, client, *bp, onUp)
		proxyCopyBufPool.Put(bp)
		closeWrite(upstream)
		_ = upstream.SetReadDeadline(time.Now().Add(halfCloseGrace))
	}()
	go func() {
		defer wg.Done()
		bp := proxyCopyBufPool.Get().(*[]byte)
		_, _ = traffic.CopyWithCount(client, upstream, *bp, onDown)
		proxyCopyBufPool.Put(bp)
		closeWrite(client)
		_ = client.SetReadDeadline(time.Now().Add(halfCloseGrace))
	}()
	wg.Wait()
	_ = client.Close()
	_ = upstream.Close()
}

func closeWrite(c net.Conn) {
	if tc, ok := c.(interface{ CloseWrite() error }); ok {
		_ = tc.CloseWrite()
	}
}

func copyRequestHeaders(dst, src http.Header) {
	bypassKey := http.CanonicalHeaderKey(sso.BypassHeaderName)
	for k, vals := range src {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] || ck == "Cookie" || ck == "Host" || ck == bypassKey {
			continue
		}
		for _, v := range vals {
			dst.Add(k, v)
		}
	}
}

func copyResponseHeaders(dst, src http.Header, baseDomain string, webvpnPort int) {
	for k, vals := range src {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] {
			continue
		}
		for _, v := range vals {
			switch ck {
			case "Location", "Access-Control-Allow-Origin":
				v = rewriter.DecodeURLsInText(v, baseDomain, webvpnPort)
			case "Set-Cookie":
				v = rewriter.RewriteSetCookieHeader(v, baseDomain)
			}
			dst.Add(k, v)
		}
	}
}

func filterAcceptEncoding(ae string) string {
	var kept []string
	for _, item := range strings.Split(ae, ",") {
		p := strings.TrimSpace(item)
		low := strings.ToLower(strings.Split(p, ";")[0])
		if low == "gzip" || low == "deflate" || low == "identity" {
			kept = append(kept, p)
		}
	}
	if len(kept) == 0 {
		return "gzip, deflate"
	}
	return strings.Join(kept, ", ")
}

func maybeDecompress(raw []byte, enc string) ([]byte, bool) {
	switch enc {
	case "", "identity":
		return raw, true
	case "gzip":
		gr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return raw, false
		}
		defer gr.Close()
		out, err := io.ReadAll(gr)
		if err != nil {
			return raw, false
		}
		return out, true
	case "deflate":
		if zr, err := zlib.NewReader(bytes.NewReader(raw)); err == nil {
			defer zr.Close()
			if out, err := io.ReadAll(zr); err == nil {
				return out, true
			}
		}
		fr := flate.NewReader(bytes.NewReader(raw))
		defer fr.Close()
		out, err := io.ReadAll(fr)
		if err != nil {
			return raw, false
		}
		return out, true
	default:
		return raw, false
	}
}

func splitHostPortDefault(primary, fallback string, defaultPort int) (string, int) {
	raw := strings.TrimSpace(primary)
	if raw == "" {
		raw = strings.TrimSpace(fallback)
	}
	if raw == "" {
		return "", defaultPort
	}
	if h, pStr, err := net.SplitHostPort(raw); err == nil {
		if p, err := strconv.Atoi(pStr); err == nil && p > 0 {
			return strings.Trim(h, "[]"), p
		}
		return strings.Trim(h, "[]"), defaultPort
	}
	return strings.Trim(raw, "[]"), defaultPort
}

func (s *Server) writeNoticePage(w http.ResponseWriter, cfg config.Config, status int, title, detail string) {
	ctrlURL := fmt.Sprintf("http://127.0.0.1:%d/", cfg.ControlPort)
	portalURL := fmt.Sprintf("https://%s/", cfg.BaseDomain)
	body := fmt.Sprintf(`<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>%s</title>
<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:620px;margin:48px auto;padding:0 20px;color:#1e293b}
.card{border:1px solid #e2e8f0;border-radius:12px;padding:24px;background:#f8fafc}
a.btn{display:inline-block;margin:8px 8px 0 0;padding:10px 16px;border-radius:6px;text-decoration:none;background:#2563eb;color:#fff}
a.btn.sec{background:#475569}</style></head>
<body><div class="card"><h2>%s</h2><p>%s</p>
<p><a class="btn" href="%s" target="_blank">1. 打开学校 WebVPN 登录</a>
<a class="btn sec" href="%s" target="_blank">2. 打开本地控制面板</a></p>
</div></body></html>`,
		html.EscapeString(title), html.EscapeString(title), html.EscapeString(detail), portalURL, ctrlURL)
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-STU-WebVPN-Error", "TWFID-Required")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

type countingReader struct {
	r      io.Reader
	onRead func(int64)
}

func (c *countingReader) Read(p []byte) (int, error) {
	n, err := c.r.Read(p)
	if n > 0 && c.onRead != nil {
		c.onRead(int64(n))
	}
	return n, err
}

type bufferedConn struct {
	net.Conn
	r *bufio.Reader
}

func wrapBufferedConn(c net.Conn, r *bufio.Reader) net.Conn {
	if r == nil || r.Buffered() == 0 {
		return c
	}
	return &bufferedConn{Conn: c, r: r}
}

func (b *bufferedConn) Read(p []byte) (int, error) {
	return b.r.Read(p)
}

type singleConnListener struct {
	conn net.Conn
	done bool
	mu   sync.Mutex
}

func newSingleConnListener(c net.Conn) *singleConnListener {
	return &singleConnListener{conn: c}
}

func (l *singleConnListener) Accept() (net.Conn, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.done {
		return nil, net.ErrClosed
	}
	l.done = true
	return l.conn, nil
}

func (l *singleConnListener) Close() error {
	l.mu.Lock()
	l.done = true
	l.mu.Unlock()
	return nil
}

func (l *singleConnListener) Addr() net.Addr {
	if l.conn != nil {
		return l.conn.LocalAddr()
	}
	return &net.TCPAddr{}
}

// ListLANIPs 返回本机可用的局域网 IPv4 地址列表（用于局域网手机代理展示）。
func ListLANIPs() []string {
	ifaces, err := net.Interfaces()
	if err != nil {
		return nil
	}
	var ips []string
	for _, iface := range ifaces {
		if (iface.Flags&net.FlagUp) == 0 || (iface.Flags&net.FlagLoopback) != 0 {
			continue
		}
		addrs, err := iface.Addrs()
		if err != nil {
			continue
		}
		for _, addr := range addrs {
			ipNet, ok := addr.(*net.IPNet)
			if !ok {
				continue
			}
			ip4 := ipNet.IP.To4()
			if ip4 == nil || ip4.IsLoopback() || ip4.IsLinkLocalUnicast() {
				continue
			}
			ips = append(ips, ip4.String())
		}
	}
	return ips
}
