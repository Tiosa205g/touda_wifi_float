package auth

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"stu-webvpn4all/internal/config"
)

type StatusSnapshot struct {
	HasTWFID        bool   `json:"has_twfid"`
	MaskedTWFID     string `json:"masked_twfid"`
	SessionExpired  bool   `json:"session_expired"`
	KeepaliveSec    int    `json:"keepalive_interval"`
	LastTime        string `json:"last_time"`
	LastResult      string `json:"last_result"`
	KeepaliveOK     int64  `json:"keepalive_ok"`
	KeepaliveFail   int64  `json:"keepalive_fail"`
	AutoLoginOK     int64  `json:"auto_login_ok"`
	LoginInProgress bool   `json:"login_in_progress"`
	HasReloginHook  bool   `json:"has_relogin_hook"`
}

// Manager 负责 TWFID 在线校验、后台定时心跳保活，以及通过回调联动主程序 Touda WiFi 自动重登刷新 TWFID。
type Manager struct {
	store    *config.Store
	onChange func()

	mu              sync.RWMutex
	sessionExpired  bool
	lastTime        string
	lastResult      string
	loginInProgress bool
	lastAutoLoginAt time.Time
	reloginURL      string
	reloginToken    string
	waiters         []chan string

	keepaliveOK   atomic.Int64
	keepaliveFail atomic.Int64
	autoLoginOK   atomic.Int64

	dialMu     sync.RWMutex
	directDial func(ctx context.Context, network, addr string) (net.Conn, error)

	stopCh   chan struct{}
	stopOnce sync.Once
}

func (m *Manager) SetDirectDialContext(fn func(ctx context.Context, network, addr string) (net.Conn, error)) {
	m.dialMu.Lock()
	m.directDial = fn
	m.dialMu.Unlock()
}

func (m *Manager) SetReloginCallback(callbackURL, token string) {
	m.mu.Lock()
	m.reloginURL = strings.TrimSpace(callbackURL)
	m.reloginToken = strings.TrimSpace(token)
	m.mu.Unlock()
}

func (m *Manager) HasReloginHook() bool {
	m.mu.RLock()
	ok := m.reloginURL != ""
	m.mu.RUnlock()
	return ok
}

func (m *Manager) dialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	m.dialMu.RLock()
	fn := m.directDial
	m.dialMu.RUnlock()
	if fn != nil {
		return fn(ctx, network, addr)
	}
	return (&net.Dialer{Timeout: 6 * time.Second}).DialContext(ctx, network, addr)
}

func NewManager(store *config.Store, onChange func()) *Manager {
	return &Manager{
		store:      store,
		onChange:   onChange,
		lastTime:   "尚未执行",
		lastResult: "等待中",
		stopCh:     make(chan struct{}),
	}
}

func (m *Manager) notifyChange() {
	if m.onChange != nil {
		m.onChange()
	}
}

func (m *Manager) Start() {
	go m.keepaliveLoop()
}

func (m *Manager) Stop() {
	m.stopOnce.Do(func() { close(m.stopCh) })
}

func (m *Manager) Snapshot() StatusSnapshot {
	twfid := m.store.ReloadTWFID(false)
	cfg := m.store.Get()
	masked := "(未配置)"
	if len(twfid) >= 8 {
		masked = twfid[:4] + "****" + twfid[len(twfid)-2:]
	} else if twfid != "" {
		masked = "(已配置)"
	}

	m.mu.RLock()
	defer m.mu.RUnlock()
	return StatusSnapshot{
		HasTWFID:        twfid != "",
		MaskedTWFID:     masked,
		SessionExpired:  m.sessionExpired,
		KeepaliveSec:    cfg.KeepaliveInterval,
		LastTime:        m.lastTime,
		LastResult:      m.lastResult,
		KeepaliveOK:     m.keepaliveOK.Load(),
		KeepaliveFail:   m.keepaliveFail.Load(),
		AutoLoginOK:     m.autoLoginOK.Load(),
		LoginInProgress: m.loginInProgress,
		HasReloginHook:  m.reloginURL != "",
	}
}

func (m *Manager) MarkExpired() {
	m.mu.Lock()
	m.sessionExpired = true
	m.mu.Unlock()
	m.notifyChange()
}

func (m *Manager) MarkAlive() {
	m.mu.Lock()
	was := m.sessionExpired
	m.sessionExpired = false
	m.mu.Unlock()
	if was {
		m.notifyChange()
	}
}

// NotifyTWFIDUpdated 在主程序推送或手动保存新 TWFID 时唤醒所有等待重登的请求。
func (m *Manager) NotifyTWFIDUpdated(twfid string) {
	val := strings.TrimSpace(twfid)
	m.mu.Lock()
	if val != "" {
		m.sessionExpired = false
		m.lastTime = time.Now().Format("15:04:05")
		m.lastResult = "已同步新 TWFID"
	}
	waiters := m.waiters
	m.waiters = nil
	m.mu.Unlock()

	for _, ch := range waiters {
		select {
		case ch <- val:
		default:
		}
		close(ch)
	}
	m.notifyChange()
}

// VerifyTWFIDOnline 向深信服网关发送一次轻量请求验证 TWFID 是否有效 (HTTP 200)。
func (m *Manager) VerifyTWFIDOnline(twfid string) (int, error) {
	cfg := m.store.Get()
	vpnHost := "www-stu-edu-cn-s." + cfg.BaseDomain
	targetURL := fmt.Sprintf("http://%s:%d/sf-webproxy/api/vpn-config", cfg.BaseDomain, cfg.WebVPNPort)

	doReq := func(proxyURL *url.URL) (int, error) {
		tr := &http.Transport{
			Proxy:                 http.ProxyURL(proxyURL),
			DialContext:           m.dialContext,
			ResponseHeaderTimeout: 6 * time.Second,
			DisableKeepAlives:     true,
		}
		if proxyURL == nil {
			tr.Proxy = nil
		}
		client := &http.Client{
			Transport: tr,
			Timeout:   8 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}
		req, err := http.NewRequest(http.MethodGet, targetURL, nil)
		if err != nil {
			return 0, err
		}
		req.Host = fmt.Sprintf("%s:%d", vpnHost, cfg.WebVPNPort)
		req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36")
		req.Header.Set("Referer", fmt.Sprintf("http://%s:%d/", vpnHost, cfg.WebVPNPort))
		req.Header.Set("Cookie", "TWFID="+twfid)
		req.Header.Set("Accept", "*/*")

		resp, err := client.Do(req)
		if err != nil {
			return 0, err
		}
		_, _ = io.CopyN(io.Discard, resp.Body, 1024)
		resp.Body.Close()
		return resp.StatusCode, nil
	}

	if cfg.UseUpstreamProxy && strings.TrimSpace(cfg.UpstreamProxy) != "" {
		rawUp := strings.TrimSpace(cfg.UpstreamProxy)
		if !strings.Contains(rawUp, "://") {
			rawUp = "http://" + rawUp
		}
		if up, err := url.Parse(rawUp); err == nil && up.Hostname() != "" {
			if st, err := doReq(up); err == nil {
				return st, nil
			}
		}
	}
	return doReq(nil)
}

func (m *Manager) refreshPortalQuietly(twfid string) {
	cfg := m.store.Get()
	client := &http.Client{
		Timeout: 6 * time.Second,
		Transport: &http.Transport{
			Proxy:             nil,
			DialContext:       m.dialContext,
			TLSClientConfig:   &tls.Config{InsecureSkipVerify: true}, //nolint:gosec
			DisableKeepAlives: true,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	req, err := http.NewRequest(http.MethodGet, "https://"+cfg.BaseDomain+"/", nil)
	if err != nil {
		return
	}
	req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36")
	req.Header.Set("Cookie", "TWFID="+twfid)
	if resp, err := client.Do(req); err == nil {
		_, _ = io.CopyN(io.Discard, resp.Body, 512)
		resp.Body.Close()
	}
}

// KeepaliveOnce 执行一次保活检测，返回是否有效。
func (m *Manager) KeepaliveOnce(allowAutoRelogin bool) bool {
	twfid := m.store.ReloadTWFID(false)
	nowStr := time.Now().Format("15:04:05")

	if twfid == "" {
		m.mu.Lock()
		m.lastTime = nowStr
		m.lastResult = "未配置 TWFID"
		m.mu.Unlock()
		m.notifyChange()
		if allowAutoRelogin {
			m.TriggerAutoRelogin(false)
		}
		return false
	}

	status, err := m.VerifyTWFIDOnline(twfid)
	if err != nil {
		m.mu.Lock()
		m.lastTime = nowStr
		m.lastResult = fmt.Sprintf("网络异常 (%v)", err)
		m.mu.Unlock()
		m.notifyChange()
		return false
	}

	if status == http.StatusOK {
		m.mu.Lock()
		m.sessionExpired = false
		m.lastTime = nowStr
		m.lastResult = "有效 (HTTP 200)"
		m.mu.Unlock()
		m.keepaliveOK.Add(1)
		go m.refreshPortalQuietly(twfid)
		m.notifyChange()
		return true
	}

	if status == 301 || status == 302 || status == 303 || status == 307 || status == 401 || status == 403 {
		m.mu.Lock()
		was := m.sessionExpired
		m.sessionExpired = true
		m.lastTime = nowStr
		m.lastResult = fmt.Sprintf("已过期 (HTTP %d)", status)
		m.mu.Unlock()
		m.keepaliveFail.Add(1)
		if !was {
			log.Printf("[保活告警] TWFID 已过期 (HTTP %d)", status)
		}
		m.notifyChange()
		if allowAutoRelogin {
			m.TriggerAutoRelogin(false)
		}
		return false
	}

	m.mu.Lock()
	m.lastTime = nowStr
	m.lastResult = fmt.Sprintf("异常状态 (HTTP %d)", status)
	m.mu.Unlock()
	m.notifyChange()
	return false
}

func (m *Manager) keepaliveLoop() {
	// 启动后 1.5 秒执行首次校验
	select {
	case <-m.stopCh:
		return
	case <-time.After(1500 * time.Millisecond):
	}

	for {
		cfg := m.store.Get()
		if cfg.KeepaliveInterval > 0 {
			m.KeepaliveOnce(cfg.Mode != config.ModeDirect)
			wait := time.Duration(cfg.KeepaliveInterval) * time.Second
			select {
			case <-m.stopCh:
				return
			case <-time.After(wait):
			}
		} else {
			select {
			case <-m.stopCh:
				return
			case <-time.After(30 * time.Second):
			}
		}
	}
}

// TriggerAutoRelogin 通知主程序 Touda WiFi 重新登录 WebVPN 并同步新的 TWFID。
func (m *Manager) TriggerAutoRelogin(manual bool) bool {
	return m.startRelogin(manual, nil)
}

// TriggerAutoReloginAndWait 触发自动重登并等待至多 timeout 获取新 TWFID。
func (m *Manager) TriggerAutoReloginAndWait(timeout time.Duration) (string, bool) {
	oldTWFID := m.store.ReloadTWFID(false)
	ch := make(chan string, 1)
	if !m.startRelogin(false, ch) {
		// 未能发起重登（例如冷却中/未启用自动重登/无回调），检查是否刚被更新
		cur := m.store.ReloadTWFID(false)
		if cur != "" && cur != oldTWFID {
			return cur, true
		}
		return "", false
	}

	select {
	case val, ok := <-ch:
		if ok && val != "" {
			return val, true
		}
		cur := m.store.ReloadTWFID(false)
		if cur != "" && cur != oldTWFID {
			return cur, true
		}
		return "", false
	case <-time.After(timeout):
		cur := m.store.ReloadTWFID(false)
		if cur != "" && cur != oldTWFID {
			return cur, true
		}
		return "", false
	case <-m.stopCh:
		return "", false
	}
}

func (m *Manager) startRelogin(manual bool, waiter chan string) bool {
	cfg := m.store.Get()
	m.mu.Lock()
	cbURL := m.reloginURL
	cbToken := m.reloginToken
	if cbURL == "" {
		m.mu.Unlock()
		return false
	}
	if m.loginInProgress {
		if waiter != nil {
			m.waiters = append(m.waiters, waiter)
		}
		m.mu.Unlock()
		return waiter != nil
	}
	if !manual {
		if !cfg.AutoLoginPopup {
			m.mu.Unlock()
			return false
		}
		cooldown := cfg.AutoLoginCooldown
		if cooldown <= 0 {
			cooldown = 60
		}
		if !m.lastAutoLoginAt.IsZero() && time.Since(m.lastAutoLoginAt) < time.Duration(cooldown)*time.Second {
			m.mu.Unlock()
			return false
		}
	}
	m.loginInProgress = true
	if waiter != nil {
		m.waiters = append(m.waiters, waiter)
	}
	m.mu.Unlock()
	m.notifyChange()

	go func() {
		var newTWFID string
		var err error
		defer func() {
			m.mu.Lock()
			m.loginInProgress = false
			if newTWFID != "" {
				m.lastAutoLoginAt = time.Time{}
				m.sessionExpired = false
				m.lastTime = time.Now().Format("15:04:05")
				m.lastResult = "有效 (主程序自动登录已更新)"
			} else {
				m.lastAutoLoginAt = time.Now()
			}
			waiters := m.waiters
			m.waiters = nil
			m.mu.Unlock()

			for _, ch := range waiters {
				select {
				case ch <- newTWFID:
				default:
				}
				close(ch)
			}
			m.notifyChange()
		}()

		newTWFID, err = m.callReloginCallback(cbURL, cbToken, manual)
		if err != nil || newTWFID == "" {
			log.Printf("[自动登录] 联动主程序刷新 TWFID 失败: %v", err)
			return
		}
		if _, err := m.store.SetTWFID(newTWFID); err != nil {
			log.Printf("[自动登录] 写入 cookie.txt 失败: %v", err)
		}
		m.autoLoginOK.Add(1)
		log.Printf("[自动登录] 主程序已自动刷新并同步新 TWFID")
	}()
	return true
}

func (m *Manager) callReloginCallback(cbURL, cbToken string, manual bool) (string, error) {
	payload, _ := json.Marshal(map[string]any{"manual": manual})
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, cbURL, bytes.NewReader(payload))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	if cbToken != "" {
		req.Header.Set("X-Control-Token", cbToken)
	}

	client := &http.Client{
		Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true},
		Timeout:   15 * time.Second,
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	var out struct {
		OK    bool   `json:"ok"`
		TWFID string `json:"twfid"`
		Error string `json:"error"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 16*1024)).Decode(&out); err != nil {
		return "", fmt.Errorf("解析回调响应失败 (HTTP %d): %w", resp.StatusCode, err)
	}
	if resp.StatusCode != http.StatusOK || !out.OK {
		if out.Error != "" {
			return "", fmt.Errorf("%s", out.Error)
		}
		return "", fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	val := config.ExtractTWFIDValue(out.TWFID)
	if val == "" {
		return "", fmt.Errorf("主程序未返回有效 TWFID")
	}
	return val, nil
}
