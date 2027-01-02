package control

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"runtime"
	"strings"
	"sync"
	"time"

	webvpnassets "stu-webvpn4all"
	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/logbuf"
	"stu-webvpn4all/internal/proxy"
	"stu-webvpn4all/internal/router"
	"stu-webvpn4all/internal/sso"
	"stu-webvpn4all/internal/tap"
	"stu-webvpn4all/internal/traffic"
)

// SysProxyState 描述当前系统代理归属与是否被其他软件（如 Clash）占用。
type SysProxyState struct {
	Active          bool   `json:"active"`
	OccupiedByOther bool   `json:"occupied_by_other"`
	ExternalDesc    string `json:"external_desc"`
}

// Capabilities 描述当前运行平台支持的系统集成能力。
type Capabilities struct {
	Tun         bool `json:"tun"`
	SystemProxy bool `json:"system_proxy"`
	WinHTTP     bool `json:"winhttp"`
	CAInstall   bool `json:"ca_install"`
}

// Hooks 将控制面板操作与代理模式、TUN 网卡、系统代理、WinHTTP、代理热重载及生命周期联动。
type Hooks struct {
	ApplyMode             func(mode string) error
	SetProxyEnabled       func(enable bool) error
	SetTunEnabled           func(enable bool) (elevating bool, err error)
	TriggerTunElevation     func()
	SetSystemProxy          func(enable bool) error
	SetWinHTTPProxy         func(enable bool) error
	SetAllowLAN             func(enable bool) error
	ProxyRunning            func() bool
	TunRunning              func() bool
	TunStandby              func() bool
	TunStatus               func() any
	IsAdmin                 func() bool
	SystemProxyActive       func() bool
	SystemProxyCachedActive func() bool
	SystemProxyState        func() SysProxyState
	WinHTTPProxyActive    func() bool
	OnRuleChanged         func()
	OnStateChanged        func()
	Shutdown              func()
	ControlToken          string
	Standalone            bool
	Capabilities          Capabilities
	PanelPasswordOverride string
	Version               string
}

type Server struct {
	store    *config.Store
	caMgr    *ca.Manager
	authMgr  *auth.Manager
	proxySrv *proxy.Server
	tracker  *traffic.Tracker
	logHub   *logbuf.Hub
	ssoMgr   *sso.Manager
	tapMgr   *tap.Manager
	hooks    Hooks

	authMu     sync.Mutex
	sessions   map[string]time.Time
	loginFails map[string]loginFailState

	mu        sync.Mutex
	ln        net.Listener
	httpSrv   *http.Server
	boundAddr string
}

func NewServer(store *config.Store, caMgr *ca.Manager, authMgr *auth.Manager, proxySrv *proxy.Server, tracker *traffic.Tracker, hooks Hooks) *Server {
	return &Server{
		store:      store,
		caMgr:      caMgr,
		authMgr:    authMgr,
		proxySrv:   proxySrv,
		tracker:    tracker,
		hooks:      hooks,
		sessions:   make(map[string]time.Time),
		loginFails: make(map[string]loginFailState),
	}
}

func (s *Server) SetLogHub(h *logbuf.Hub) {
	s.logHub = h
}

func (s *Server) SetSSOManager(m *sso.Manager) {
	s.mu.Lock()
	s.ssoMgr = m
	s.mu.Unlock()
}

func (s *Server) getSSOManager() *sso.Manager {
	s.mu.Lock()
	m := s.ssoMgr
	s.mu.Unlock()
	return m
}

func (s *Server) SetTapManager(m *tap.Manager) {
	s.mu.Lock()
	s.tapMgr = m
	s.mu.Unlock()
}

func (s *Server) getTapManager() *tap.Manager {
	s.mu.Lock()
	m := s.tapMgr
	s.mu.Unlock()
	return m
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
	return fmt.Sprintf("%s:%d", host, cfg.ControlPort)
}

func (s *Server) Start() error {
	return s.restartOnAddr(s.desiredBindAddr())
}

// ReloadBind 当 allow_lan 切换时热切换控制面板监听地址 (127.0.0.1 <-> 0.0.0.0)。
func (s *Server) ReloadBind() error {
	want := s.desiredBindAddr()
	s.mu.Lock()
	cur := s.boundAddr
	s.mu.Unlock()
	if cur == want {
		return nil
	}
	return s.restartOnAddr(want)
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/", s.handleIndex)
	mux.HandleFunc("/panel/login", s.handlePanelLogin)
	mux.HandleFunc("/panel/logout", s.handlePanelLogout)
	mux.HandleFunc("/panel/password", s.handlePanelPassword)
	mux.HandleFunc("/status", s.handleStatus)
	mux.HandleFunc("/traffic", s.handleTraffic)
	mux.HandleFunc("/mode", s.handleMode)
	mux.HandleFunc("/settings", s.handleSettings)
	mux.HandleFunc("/twfid", s.handleTWFID)
	mux.HandleFunc("/sso/sync", s.handleSSOSync)
	mux.HandleFunc("/sso/clear", s.handleSSOClear)
	mux.HandleFunc("/tap/register", s.handleTapRegister)
	mux.HandleFunc("/tap/unregister", s.handleTapUnregister)
	mux.HandleFunc("/keepalive", s.handleKeepalive)
	mux.HandleFunc("/login", s.handleLogin)
	mux.HandleFunc("/shutdown", s.handleShutdown)
	mux.HandleFunc("/logs", s.handleLogs)
	mux.HandleFunc("/logs/stream", s.handleLogsStream)
	mux.HandleFunc("/logs/clear", s.handleLogsClear)
	mux.HandleFunc("/bypass/clear", s.handleBypassClear)
	mux.HandleFunc("/bypass/pin", s.handleBypassPin)
	mux.HandleFunc("/cert/install", s.handleCertInstall)
	mux.HandleFunc("/cert/uninstall", s.handleCertUninstall)
	mux.HandleFunc("/ca.crt", s.handleDownloadCA)
	mux.HandleFunc("/proxy.pac", s.handlePAC)
	mux.HandleFunc("/clash-script.js", s.handleClashScript)
	return mux
}

func (s *Server) restartOnAddr(addr string) error {
	s.mu.Lock()
	oldSrv := s.httpSrv
	oldLn := s.ln
	s.httpSrv = nil
	s.ln = nil
	s.boundAddr = ""
	s.mu.Unlock()

	if oldSrv != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		_ = oldSrv.Shutdown(ctx)
		cancel()
	}
	if oldLn != nil {
		_ = oldLn.Close()
	}

	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}

	srv := &http.Server{
		Handler:           s.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	s.mu.Lock()
	s.ln = ln
	s.httpSrv = srv
	s.boundAddr = ln.Addr().String()
	s.mu.Unlock()

	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			log.Printf("[控制面板] Serve 结束: %v", err)
		}
	}()
	return nil
}

func (s *Server) Stop() {
	s.mu.Lock()
	srv := s.httpSrv
	ln := s.ln
	s.httpSrv = nil
	s.ln = nil
	s.boundAddr = ""
	s.mu.Unlock()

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
}

func isLoopbackRequest(r *http.Request) bool {
	host, _, err := net.SplitHostPort(strings.TrimSpace(r.RemoteAddr))
	if err != nil {
		host = strings.TrimSpace(r.RemoteAddr)
	}
	ip := net.ParseIP(strings.Trim(host, "[]"))
	return ip != nil && ip.IsLoopback()
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) requireLocalPost(w http.ResponseWriter, r *http.Request) bool {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "Method not allowed"})
		return false
	}
	if isLoopbackRequest(r) {
		return true
	}
	if s.hooks.Standalone {
		if s.hasValidSession(r) || s.hasValidControlToken(r) {
			return true
		}
		writeJSON(w, http.StatusUnauthorized, map[string]any{
			"error":         "请先输入面板密码登录",
			"auth_required": true,
			"standalone":    true,
		})
		return false
	}
	writeJSON(w, http.StatusForbidden, map[string]string{"error": "仅允许本机修改代理配置"})
	return false
}

func (s *Server) handleIndex(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(dashboardHTML))
}

func (s *Server) trafficPayload() traffic.Snapshot {
	if s.tracker == nil {
		return traffic.Snapshot{
			ProxyUpText: "0 B", ProxyDownText: "0 B",
			DirectUpText: "0 B", DirectDownText: "0 B",
			UpText: "0 B", DownText: "0 B",
		}
	}
	return s.tracker.Snapshot()
}

func (s *Server) handleTraffic(w http.ResponseWriter, r *http.Request) {
	if !s.requireStandaloneReadAuth(w, r) {
		return
	}
	cfg := s.store.Get()
	proxyRunning := cfg.ProxyEnabled
	if s.hooks.ProxyRunning != nil {
		proxyRunning = s.hooks.ProxyRunning()
	} else if s.proxySrv != nil {
		proxyRunning = s.proxySrv.IsRunning() && !s.proxySrv.IsBridgeActive()
	}
	clashBridgeActive := s.proxySrv != nil && s.proxySrv.IsBridgeActive()
	tunRunning := false
	if s.hooks.TunRunning != nil {
		tunRunning = s.hooks.TunRunning()
	}
	tunStandby := s.hooks.TunStandby != nil && s.hooks.TunStandby()
	sysProxyActive := cfg.SystemProxy && proxyRunning
	if s.hooks.SystemProxyCachedActive != nil {
		sysProxyActive = s.hooks.SystemProxyCachedActive() && proxyRunning
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"active":                proxyRunning || clashBridgeActive || tunRunning,
		"mode":                  cfg.Mode,
		"proxy_running":         proxyRunning,
		"clash_bridge_active":   clashBridgeActive,
		"tun_enabled":           cfg.TunEnabled || tunRunning || tunStandby,
		"tun_running":           tunRunning,
		"tun_standby_for_clash": !tunRunning && tunStandby,
		"system_proxy_active":   sysProxyActive,
		"direct_passthrough":    cfg.DirectPassthrough,
		"traffic":               s.trafficPayload(),
	})
}

func (s *Server) handleStatus(w http.ResponseWriter, r *http.Request) {
	if !s.requireStandaloneReadAuth(w, r) {
		return
	}
	cfg := s.store.Get()
	cfg.PanelPasswordHash = ""
	sysState := SysProxyState{Active: cfg.SystemProxy && cfg.ProxyEnabled}
	if s.hooks.SystemProxyState != nil {
		sysState = s.hooks.SystemProxyState()
	} else if s.hooks.SystemProxyActive != nil {
		sysState.Active = s.hooks.SystemProxyActive()
	}
	winhttpActive := false
	if s.hooks.WinHTTPProxyActive != nil {
		winhttpActive = s.hooks.WinHTTPProxyActive()
	}
	proxyRunning := cfg.ProxyEnabled
	if s.hooks.ProxyRunning != nil {
		proxyRunning = s.hooks.ProxyRunning()
	} else if s.proxySrv != nil {
		proxyRunning = s.proxySrv.IsRunning() && !s.proxySrv.IsBridgeActive()
	}
	clashBridgeActive := s.proxySrv != nil && s.proxySrv.IsBridgeActive()
	var tunStatus any = map[string]any{"running": false}
	if s.hooks.TunStatus != nil {
		tunStatus = s.hooks.TunStatus()
	}
	isAdmin := false
	if s.hooks.IsAdmin != nil {
		isAdmin = s.hooks.IsAdmin()
	}
	proxyAddr := ""
	var stats proxy.Stats
	var autoBypass []proxy.AutoBypassItem
	var tlsFailed []proxy.TLSFailedItem
	if s.proxySrv != nil {
		proxyAddr = s.proxySrv.ListenAddr()
		stats = s.proxySrv.Stats()
		autoBypass = s.proxySrv.ListAutoBypassHosts()
		tlsFailed = s.proxySrv.ListTLSFailedHosts()
	}

	isLocal := isLoopbackRequest(r)
	canManage := s.canManageRequest(r)
	payload := map[string]any{
		"config":                cfg,
		"auth":                  s.authMgr.Snapshot(),
		"stats":                 stats,
		"auto_bypass_hosts":     autoBypass,
		"tls_failed_hosts":      tlsFailed,
		"proxy_addr":            proxyAddr,
		"proxy_running":         proxyRunning,
		"clash_bridge_active":   clashBridgeActive,
		"tun_status":            tunStatus,
		"is_admin":              isAdmin,
		"control_addr":          s.ListenAddr(),
		"data_dir":              s.store.DataDir(),
		"system_proxy_active":   sysState.Active,
		"system_proxy_occupied": sysState.OccupiedByOther,
		"system_proxy_external": sysState.ExternalDesc,
		"winhttp_proxy_active":  winhttpActive,
		"lan_ips":               proxy.ListLANIPs(),
		"local_lan_subnets":     router.LocalLANSubnetStrings(),
		"is_local_client":       isLocal,
		"can_manage":            canManage,
		"standalone":            s.hooks.Standalone,
		"platform":              runtime.GOOS,
		"arch":                  runtime.GOARCH,
		"version":               s.hooks.Version,
		"capabilities":          s.hooks.Capabilities,
		"panel_auth": map[string]any{
			"enabled":                   s.hooks.Standalone,
			"authenticated":             s.hasValidSession(r),
			"required":                  s.hooks.Standalone && !isLocal && !canManage,
			"using_default":             s.IsUsingDefaultPanelPassword(),
			"overridden_by_env_or_flag": s.hooks.PanelPasswordOverride != "",
		},
		"ca": map[string]any{
			"installed":  s.caMgr.IsInstalledInWindows(),
			"thumbprint": s.caMgr.Thumbprint(),
			"path":       s.caMgr.CertPath(),
		},
		"traffic": s.trafficPayload(),
	}
	if ssoMgr := s.getSSOManager(); ssoMgr != nil {
		payload["sso"] = ssoMgr.Snapshot()
	}
	if tapMgr := s.getTapManager(); tapMgr != nil {
		payload["tap"] = tapMgr.Snapshot()
	}
	writeJSON(w, http.StatusOK, payload)
}

func (s *Server) handleMode(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	var req struct {
		Mode string `json:"mode"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	mode, ok := config.NormalizeRule(req.Mode)
	if !ok {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "不支持的分流规则: " + req.Mode})
		return
	}
	var err error
	if s.hooks.ApplyMode != nil {
		err = s.hooks.ApplyMode(mode)
	} else {
		err = s.store.Update(func(c *config.Config) {
			c.Mode = mode
		})
	}
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "mode": mode})
}

func (s *Server) handleSettings(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	var req struct {
		ProxyEnabled       *bool     `json:"proxy_enabled"`
		TunEnabled         *bool     `json:"tun_enabled"`
		DirectPassthrough  *bool     `json:"direct_passthrough"`
		UseUpstreamProxy   *bool     `json:"use_upstream_proxy"`
		SystemProxy        *bool     `json:"system_proxy"`
		WinHTTPProxy       *bool     `json:"winhttp_proxy"`
		AllowLAN           *bool     `json:"allow_lan"`
		IncludeAcademic    *bool     `json:"include_academic"`
		BypassLocalLAN     *bool     `json:"bypass_local_lan"`
		UpstreamProxy      *string   `json:"upstream_proxy"`
		KeepaliveInterval  *int      `json:"keepalive_interval"`
		AutoLoginPopup     *bool     `json:"auto_login_popup"`
		BypassDomains      *[]string `json:"bypass_domains"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}

	if req.ProxyEnabled != nil {
		if s.hooks.SetProxyEnabled != nil {
			if err := s.hooks.SetProxyEnabled(*req.ProxyEnabled); err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
				return
			}
		} else {
			_ = s.store.Update(func(c *config.Config) {
				c.ProxyEnabled = *req.ProxyEnabled
				if !c.ProxyEnabled {
					c.SystemProxy = false
				}
			})
		}
	}

	if req.SystemProxy != nil {
		if s.hooks.SetSystemProxy != nil {
			if err := s.hooks.SetSystemProxy(*req.SystemProxy); err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
				return
			}
		} else {
			_ = s.store.Update(func(c *config.Config) {
				if c.ProxyEnabled {
					c.SystemProxy = *req.SystemProxy
				}
			})
		}
	}

	if req.WinHTTPProxy != nil {
		if s.hooks.SetWinHTTPProxy != nil {
			if err := s.hooks.SetWinHTTPProxy(*req.WinHTTPProxy); err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
				return
			}
		}
	}

	needSimpleUpdate := req.DirectPassthrough != nil || req.UseUpstreamProxy != nil ||
		req.IncludeAcademic != nil || req.BypassLocalLAN != nil || req.UpstreamProxy != nil || req.KeepaliveInterval != nil ||
		req.AutoLoginPopup != nil || req.BypassDomains != nil
	if needSimpleUpdate {
		err := s.store.Update(func(c *config.Config) {
			if req.DirectPassthrough != nil {
				c.DirectPassthrough = *req.DirectPassthrough
			}
			if req.UseUpstreamProxy != nil {
				c.UseUpstreamProxy = *req.UseUpstreamProxy
			}
			if req.IncludeAcademic != nil {
				c.IncludeAcademic = *req.IncludeAcademic
			}
			if req.BypassLocalLAN != nil {
				c.BypassLocalLAN = *req.BypassLocalLAN
			}
			if req.UpstreamProxy != nil {
				c.UpstreamProxy = strings.TrimSpace(*req.UpstreamProxy)
			}
			if req.KeepaliveInterval != nil && *req.KeepaliveInterval >= 0 {
				c.KeepaliveInterval = *req.KeepaliveInterval
			}
			if req.AutoLoginPopup != nil {
				c.AutoLoginPopup = *req.AutoLoginPopup
			}
			if req.BypassDomains != nil {
				c.BypassDomains = cleanDomainList(*req.BypassDomains)
			}
		})
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
			return
		}
		if req.DirectPassthrough != nil && !*req.DirectPassthrough && s.proxySrv != nil {
			s.proxySrv.ClearAutoBypassHosts()
		}
		if (req.DirectPassthrough != nil || req.IncludeAcademic != nil || req.BypassLocalLAN != nil || req.BypassDomains != nil) && s.hooks.OnRuleChanged != nil {
			s.hooks.OnRuleChanged()
		}
	}

	elevating := false
	if req.TunEnabled != nil {
		if s.hooks.SetTunEnabled != nil {
			elev, err := s.hooks.SetTunEnabled(*req.TunEnabled)
			if err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
				return
			}
			elevating = elev
		} else {
			_ = s.store.Update(func(c *config.Config) {
				c.TunEnabled = *req.TunEnabled
			})
		}
	}

	// 需要 UAC 提权重启时先写出并 flush HTTP 响应，再异步停止监听与拉起 UAC，避免调用方遭遇 RemoteDisconnected
	if elevating && s.hooks.TriggerTunElevation != nil {
		if s.hooks.OnStateChanged != nil {
			s.hooks.OnStateChanged()
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "elevating": true})
		if fl, ok := w.(http.Flusher); ok {
			fl.Flush()
		}
		go func() {
			time.Sleep(80 * time.Millisecond)
			s.hooks.TriggerTunElevation()
		}()
		return
	}

	// 允许局域网切换可能触发控制面板热重启，放在响应写出后再异步重启控制面板监听，避免断开当前 HTTP 响应
	if req.AllowLAN != nil {
		enable := *req.AllowLAN
		if s.hooks.SetAllowLAN != nil {
			if err := s.store.Update(func(c *config.Config) { c.AllowLAN = enable }); err != nil {
				writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "allow_lan": enable})
			go func() {
				time.Sleep(120 * time.Millisecond)
				if err := s.hooks.SetAllowLAN(enable); err != nil {
					log.Printf("[控制面板] 切换局域网监听失败: %v", err)
				}
			}()
			return
		}
		_ = s.store.Update(func(c *config.Config) { c.AllowLAN = enable })
	}

	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "elevating": elevating})
}

func (s *Server) handleTWFID(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	var req struct {
		TWFID string `json:"twfid"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	val, err := s.store.SetTWFID(req.TWFID)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "TWFID 格式无效"})
		return
	}
	s.authMgr.NotifyTWFIDUpdated(val)
	go s.authMgr.KeepaliveOnce(false)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) requireLocalControlToken(w http.ResponseWriter, r *http.Request) bool {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "Method not allowed"})
		return false
	}
	if !isLoopbackRequest(r) {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "仅允许本机操作 SSO 同步接口"})
		return false
	}
	if s.hooks.ControlToken != "" && r.Header.Get("X-Control-Token") != s.hooks.ControlToken {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "invalid control token"})
		return false
	}
	return true
}

func (s *Server) handleSSOSync(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalControlToken(w, r) {
		return
	}
	ssoMgr := s.getSSOManager()
	if ssoMgr == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "SSO 管理器未启用"})
		return
	}
	var req sso.UpdateRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	routeChanged := ssoMgr.Update(req)
	if routeChanged && s.hooks.OnRuleChanged != nil {
		s.hooks.OnRuleChanged()
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "sso": ssoMgr.Snapshot()})
}

func (s *Server) handleSSOClear(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalControlToken(w, r) {
		return
	}
	ssoMgr := s.getSSOManager()
	if ssoMgr == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "SSO 管理器未启用"})
		return
	}
	var req struct {
		Disable bool `json:"disable"`
	}
	_ = json.NewDecoder(r.Body).Decode(&req)
	routeChanged := ssoMgr.Clear(req.Disable)
	if routeChanged && s.hooks.OnRuleChanged != nil {
		s.hooks.OnRuleChanged()
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "sso": ssoMgr.Snapshot()})
}

func (s *Server) handleTapRegister(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalControlToken(w, r) {
		return
	}
	tapMgr := s.getTapManager()
	if tapMgr == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "Tap 管理器未启用"})
		return
	}
	var req tap.Registration
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	routeChanged, err := tapMgr.Register(req)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	if routeChanged && s.hooks.OnRuleChanged != nil {
		s.hooks.OnRuleChanged()
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "tap": tapMgr.Snapshot()})
}

func (s *Server) handleTapUnregister(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalControlToken(w, r) {
		return
	}
	tapMgr := s.getTapManager()
	if tapMgr == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "Tap 管理器未启用"})
		return
	}
	var req struct {
		ID string `json:"id"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	routeChanged := tapMgr.Unregister(req.ID)
	if routeChanged && s.hooks.OnRuleChanged != nil {
		s.hooks.OnRuleChanged()
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "tap": tapMgr.Snapshot()})
}

func (s *Server) handleKeepalive(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	ok := s.authMgr.KeepaliveOnce(false)
	writeJSON(w, http.StatusOK, map[string]any{"ok": ok, "auth": s.authMgr.Snapshot()})
}

func (s *Server) handleLogin(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	started := s.authMgr.TriggerAutoRelogin(true)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "started": started})
}

func (s *Server) handleShutdown(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if s.hooks.ControlToken != "" && r.Header.Get("X-Control-Token") != s.hooks.ControlToken {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "invalid control token"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	if s.hooks.Shutdown != nil {
		go func() {
			time.Sleep(50 * time.Millisecond)
			s.hooks.Shutdown()
		}()
	}
}

func (s *Server) handleLogs(w http.ResponseWriter, r *http.Request) {
	if s.hooks.Standalone {
		if !s.requireStandaloneReadAuth(w, r) {
			return
		}
	} else if !isLoopbackRequest(r) {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "仅允许本机查看实时流量日志"})
		return
	}
	var entries []logbuf.Entry
	if s.logHub != nil {
		entries = s.logHub.Recent(200)
	}
	writeJSON(w, http.StatusOK, map[string]any{"entries": entries})
}

func (s *Server) handleLogsStream(w http.ResponseWriter, r *http.Request) {
	if s.hooks.Standalone {
		if !isLoopbackRequest(r) && !s.hasValidSession(r) && !s.hasValidControlToken(r) {
			http.Error(w, "Unauthorized", http.StatusUnauthorized)
			return
		}
	} else if !isLoopbackRequest(r) {
		http.Error(w, "Forbidden", http.StatusForbidden)
		return
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "Streaming unsupported", http.StatusInternalServerError)
		return
	}

	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")

	sendEntry := func(e logbuf.Entry) bool {
		b, err := json.Marshal(e)
		if err != nil {
			return true
		}
		if _, err := fmt.Fprintf(w, "data: %s\n\n", b); err != nil {
			return false
		}
		flusher.Flush()
		return true
	}

	if s.logHub == nil {
		_, _ = fmt.Fprint(w, ": no log hub\n\n")
		flusher.Flush()
		return
	}

	// 先订阅再读历史，避免间隙丢日志；用 lastID 去重
	ch, unsub := s.logHub.Subscribe()
	defer unsub()

	var lastID uint64
	for _, e := range s.logHub.Recent(120) {
		if !sendEntry(e) {
			return
		}
		if e.ID > lastID {
			lastID = e.ID
		}
	}

	ping := time.NewTicker(25 * time.Second)
	defer ping.Stop()

	ctx := r.Context()
	for {
		select {
		case <-ctx.Done():
			return
		case e, ok := <-ch:
			if !ok {
				return
			}
			if e.ID <= lastID {
				continue
			}
			lastID = e.ID
			if !sendEntry(e) {
				return
			}
		case <-ping.C:
			if _, err := fmt.Fprint(w, ": ping\n\n"); err != nil {
				return
			}
			flusher.Flush()
		}
	}
}

func (s *Server) handleLogsClear(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if s.logHub != nil {
		s.logHub.Clear()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func cleanDomainList(in []string) []string {
	seen := make(map[string]bool)
	out := make([]string, 0, len(in))
	for _, raw := range in {
		item := strings.ToLower(strings.TrimSpace(raw))
		if item == "" || seen[item] {
			continue
		}
		seen[item] = true
		out = append(out, item)
	}
	return out
}

func (s *Server) handleBypassClear(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if s.proxySrv != nil {
		s.proxySrv.ClearAutoBypassHosts()
		s.proxySrv.ClearTLSFailedHosts()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleBypassPin(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	var req struct {
		Host string `json:"host"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	host := strings.ToLower(strings.TrimSpace(req.Host))
	if host == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "主机名不能为空"})
		return
	}
	if err := s.store.Update(func(c *config.Config) {
		c.BypassDomains = cleanDomainList(append(c.BypassDomains, host))
	}); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	if s.proxySrv != nil {
		s.proxySrv.RemoveTLSFailedHost(host)
	}
	if s.hooks.OnRuleChanged != nil {
		s.hooks.OnRuleChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleCertInstall(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if err := s.caMgr.InstallToWindows(); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "installed": true})
}

func (s *Server) handleCertUninstall(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if err := s.caMgr.UninstallFromWindows(); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	if s.hooks.OnStateChanged != nil {
		s.hooks.OnStateChanged()
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "installed": false})
}

func (s *Server) handleDownloadCA(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/x-x509-ca-cert")
	w.Header().Set("Content-Disposition", `attachment; filename="STU-WebVPN-RootCA.crt"`)
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(s.caMgr.RootPEM())
}

func (s *Server) handlePAC(w http.ResponseWriter, r *http.Request) {
	proxyHost := "127.0.0.1"
	if h, _, err := net.SplitHostPort(r.Host); err == nil && h != "" {
		proxyHost = strings.Trim(h, "[]")
	} else if r.Host != "" {
		proxyHost = strings.Trim(r.Host, "[]")
	}
	if proxyHost == "localhost" {
		proxyHost = "127.0.0.1"
	}
	rt := router.New(s.store.Get())
	isLocal := isLoopbackRequest(r)
	seen := make(map[string]bool)
	var extraHosts []string
	addExtra := func(h string) {
		k := strings.ToLower(strings.TrimSpace(h))
		if k != "" && !seen[k] {
			seen[k] = true
			extraHosts = append(extraHosts, k)
		}
	}
	if ssoMgr := s.getSSOManager(); ssoMgr != nil && ssoMgr.ShouldInterceptDirect(ssoMgr.Host(), isLocal) {
		addExtra(ssoMgr.Host())
	}
	if tapMgr := s.getTapManager(); tapMgr != nil {
		for _, h := range tapMgr.DirectInterceptHosts(isLocal) {
			addExtra(h)
		}
	}
	w.Header().Set("Content-Type", "application/x-ns-proxy-autoconfig; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(rt.GeneratePACWithSSO(proxyHost, extraHosts)))
}

func (s *Server) handleClashScript(w http.ResponseWriter, r *http.Request) {
	if !s.requireStandaloneReadAuth(w, r) {
		return
	}
	cfg := s.store.Get()
	script := string(webvpnassets.ClashVergeOverrideJS)
	if cfg.ProxyPort > 0 && cfg.ProxyPort != config.DefaultProxyPort {
		script = strings.ReplaceAll(script, fmt.Sprintf("port: %d", config.DefaultProxyPort), fmt.Sprintf("port: %d", cfg.ProxyPort))
		script = strings.ReplaceAll(script, fmt.Sprintf("127.0.0.1:%d", config.DefaultProxyPort), fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort))
	}
	w.Header().Set("Content-Type", "application/javascript; charset=utf-8")
	if r.URL.Query().Get("download") == "1" {
		w.Header().Set("Content-Disposition", `attachment; filename="clash_verge_override.js"`)
	}
	_, _ = w.Write([]byte(script))
}
