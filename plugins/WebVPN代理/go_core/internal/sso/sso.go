package sso

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	DefaultHost      = "sso.stu.edu.cn"
	BypassHeaderName = "X-STU-SSO-Bypass"
	reloginCooldown  = 15 * time.Second
)

// StatusSnapshot is the redacted SSO sync status exposed over /status.
// It never includes plaintext Cookie values.
type StatusSnapshot struct {
	Enabled            bool   `json:"enabled"`
	Host               string `json:"host"`
	Username           string `json:"username"`
	HasSession         bool   `json:"has_session"`
	MaskedTGC          string `json:"masked_tgc"`
	AllowLAN           bool   `json:"allow_lan"`
	DirectIntercept    bool   `json:"direct_intercept"`
	LogoutCooldownSec  int    `json:"logout_cooldown_sec"`
	Paused             bool   `json:"paused"`
	PausedRemainingSec int    `json:"paused_remaining_sec"`
	LoginInProgress    bool   `json:"login_in_progress"`
	LastSyncTime       string `json:"last_sync_time"`
	LastResult         string `json:"last_result"`
	InjectCount        int64  `json:"inject_count"`
	ReloginOK          int64  `json:"relogin_ok"`
	ReloginFail        int64  `json:"relogin_fail"`
}

// UpdateRequest updates in-memory SSO synchronization state from POST /sso/sync.
type UpdateRequest struct {
	Enabled           *bool             `json:"enabled"`
	Host              *string           `json:"host"`
	Username          *string           `json:"username"`
	Cookies           map[string]string `json:"cookies"`
	ReplaceCookies    bool              `json:"replace_cookies"`
	AllowLAN          *bool             `json:"allow_lan"`
	DirectIntercept   *bool             `json:"direct_intercept"`
	LogoutCooldownSec *int              `json:"logout_cooldown_sec"`
	ReloginURL        *string           `json:"relogin_url"`
	ReloginToken      *string           `json:"relogin_token"`
	Resume            bool              `json:"resume"`
}

// Manager holds STU CAS SSO session cookies purely in memory and coordinates
// injection, browser logout cooldown protection, and automatic silent relogin.
type Manager struct {
	mu                sync.RWMutex
	enabled           bool
	host              string
	username          string
	cookies           map[string]string
	allowLAN          bool
	directIntercept   bool
	logoutCooldownSec int
	pausedUntil       time.Time
	reloginURL        string
	reloginToken      string
	bypassToken       string

	loginInProgress bool
	lastSyncTime    string
	lastResult      string
	lastAutoLoginAt time.Time
	waiters         []chan bool

	injectCount atomic.Int64
	reloginOK   atomic.Int64
	reloginFail atomic.Int64
}

func NewManager(bypassToken string) *Manager {
	return &Manager{
		host:              DefaultHost,
		cookies:           make(map[string]string),
		directIntercept:   true,
		logoutCooldownSec: 120,
		bypassToken:       strings.TrimSpace(bypassToken),
		lastResult:        "未启用",
	}
}

func normalizeHost(h string) string {
	s := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(h)), "[]"), ".")
	if s == "" {
		return DefaultHost
	}
	return s
}

func normalizeCookies(in map[string]string) map[string]string {
	out := make(map[string]string, len(in))
	for k, v := range in {
		name := strings.TrimSpace(k)
		val := strings.TrimSpace(v)
		if name == "" || val == "" {
			continue
		}
		out[name] = val
	}
	return out
}

func maskCookieValue(val string) string {
	v := strings.TrimSpace(val)
	if v == "" {
		return ""
	}
	if strings.HasPrefix(v, "TGT-") && len(v) > 8 {
		return "TGT-****" + v[len(v)-4:]
	}
	if len(v) >= 8 {
		return v[:4] + "****" + v[len(v)-2:]
	}
	return "(已配置)"
}

func findCookieCaseInsensitive(cookies map[string]string, name string) (string, string, bool) {
	for k, v := range cookies {
		if strings.EqualFold(k, name) {
			return k, v, true
		}
	}
	return "", "", false
}

func isManagedCookieName(name string, managed map[string]string) bool {
	if strings.EqualFold(name, "TGC") || strings.EqualFold(name, "CASTGC") {
		return true
	}
	_, _, ok := findCookieCaseInsensitive(managed, name)
	return ok
}

// Update atomically updates policy fields, callback settings, and in-memory cookies.
// Returns true if routing/intercept settings changed (enabled, host, or direct_intercept).
func (m *Manager) Update(req UpdateRequest) bool {
	var waiters []chan bool
	var notifyOK bool

	m.mu.Lock()
	prevEnabled := m.enabled
	prevHost := m.host
	prevDirect := m.directIntercept

	if req.Enabled != nil {
		m.enabled = *req.Enabled
		if !m.enabled {
			m.lastResult = "已禁用"
		} else if m.lastResult == "未启用" || m.lastResult == "已禁用" {
			m.lastResult = "已启用"
		}
	}
	if req.Host != nil {
		m.host = normalizeHost(*req.Host)
	}
	if req.Username != nil {
		m.username = strings.TrimSpace(*req.Username)
	}
	if req.AllowLAN != nil {
		m.allowLAN = *req.AllowLAN
	}
	if req.DirectIntercept != nil {
		m.directIntercept = *req.DirectIntercept
	}
	if req.LogoutCooldownSec != nil && *req.LogoutCooldownSec >= 0 {
		m.logoutCooldownSec = *req.LogoutCooldownSec
	}
	if req.ReloginURL != nil {
		m.reloginURL = strings.TrimSpace(*req.ReloginURL)
	}
	if req.ReloginToken != nil {
		m.reloginToken = strings.TrimSpace(*req.ReloginToken)
	}
	if req.Resume {
		m.pausedUntil = time.Time{}
		if m.enabled {
			m.lastResult = "已恢复注入"
		}
	}
	if req.ReplaceCookies || req.Cookies != nil {
		cleaned := normalizeCookies(req.Cookies)
		if req.ReplaceCookies {
			m.cookies = cleaned
		} else {
			if m.cookies == nil {
				m.cookies = make(map[string]string, len(cleaned))
			}
			for k, v := range cleaned {
				if oldKey, _, exists := findCookieCaseInsensitive(m.cookies, k); exists && oldKey != k {
					delete(m.cookies, oldKey)
				}
				m.cookies[k] = v
			}
		}
		if len(cleaned) > 0 {
			m.lastSyncTime = time.Now().Format("15:04:05")
			m.lastResult = "已同步 SSO 会话"
			m.lastAutoLoginAt = time.Time{}
			notifyOK = true
			if len(m.waiters) > 0 {
				waiters = m.waiters
				m.waiters = nil
			}
		}
	}

	routeChanged := prevEnabled != m.enabled || prevHost != m.host || prevDirect != m.directIntercept
	m.mu.Unlock()

	for _, ch := range waiters {
		select {
		case ch <- notifyOK:
		default:
		}
		close(ch)
	}
	return routeChanged
}

// Clear wipes in-memory SSO cookies and optionally disables synchronization.
// Returns true if routing/intercept settings changed.
func (m *Manager) Clear(disable bool) bool {
	m.mu.Lock()
	prevEnabled := m.enabled
	prevDirect := m.directIntercept
	m.cookies = make(map[string]string)
	m.username = ""
	m.pausedUntil = time.Time{}
	m.lastAutoLoginAt = time.Time{}
	if disable {
		m.enabled = false
		m.reloginURL = ""
		m.reloginToken = ""
		m.lastResult = "已禁用"
	} else {
		m.lastResult = "已清除会话"
	}
	waiters := m.waiters
	m.waiters = nil
	routeChanged := prevEnabled != m.enabled || prevDirect != m.directIntercept
	m.mu.Unlock()

	for _, ch := range waiters {
		select {
		case ch <- false:
		default:
		}
		close(ch)
	}
	return routeChanged
}

// Snapshot returns a safe, redacted status view.
func (m *Manager) Snapshot() StatusSnapshot {
	now := time.Now()
	m.mu.RLock()
	defer m.mu.RUnlock()

	hasSession := len(m.cookies) > 0
	maskedTGC := ""
	if _, val, ok := findCookieCaseInsensitive(m.cookies, "TGC"); ok {
		maskedTGC = maskCookieValue(val)
	} else if _, val, ok := findCookieCaseInsensitive(m.cookies, "CASTGC"); ok {
		maskedTGC = maskCookieValue(val)
	} else if hasSession {
		maskedTGC = "(已配置)"
	}

	paused := false
	pausedRem := 0
	if !m.pausedUntil.IsZero() && now.Before(m.pausedUntil) {
		paused = true
		rem := int(time.Until(m.pausedUntil).Seconds())
		if rem < 1 {
			rem = 1
		}
		pausedRem = rem
	}

	return StatusSnapshot{
		Enabled:            m.enabled,
		Host:               m.host,
		Username:           m.username,
		HasSession:         hasSession,
		MaskedTGC:          maskedTGC,
		AllowLAN:           m.allowLAN,
		DirectIntercept:    m.directIntercept,
		LogoutCooldownSec:  m.logoutCooldownSec,
		Paused:             paused,
		PausedRemainingSec: pausedRem,
		LoginInProgress:    m.loginInProgress,
		LastSyncTime:       m.lastSyncTime,
		LastResult:         m.lastResult,
		InjectCount:        m.injectCount.Load(),
		ReloginOK:          m.reloginOK.Load(),
		ReloginFail:        m.reloginFail.Load(),
	}
}

func (m *Manager) Host() string {
	m.mu.RLock()
	defer m.mu.RUnlock()
	if m.host == "" {
		return DefaultHost
	}
	return m.host
}

func (m *Manager) MatchesHost(host string) bool {
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	if h == "" {
		return false
	}
	m.mu.RLock()
	target := m.host
	m.mu.RUnlock()
	if target == "" {
		target = DefaultHost
	}
	return h == target
}

func (m *Manager) AllowLAN() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.allowLAN
}

func (m *Manager) IsPaused() bool {
	m.mu.RLock()
	until := m.pausedUntil
	m.mu.RUnlock()
	return !until.IsZero() && time.Now().Before(until)
}

func (m *Manager) HasCookies() bool {
	m.mu.RLock()
	has := len(m.cookies) > 0
	m.mu.RUnlock()
	return has
}

func (m *Manager) ShouldInterceptDirect(host string, isLocal bool) bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	if !m.enabled || !m.directIntercept {
		return false
	}
	if !isLocal && !m.allowLAN {
		return false
	}
	if !m.pausedUntil.IsZero() && time.Now().Before(m.pausedUntil) {
		return false
	}
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	target := m.host
	if target == "" {
		target = DefaultHost
	}
	return h == target
}

func (m *Manager) ShouldInject(host string, isLocal bool) bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	if !m.enabled {
		return false
	}
	if !isLocal && !m.allowLAN {
		return false
	}
	if !m.pausedUntil.IsZero() && time.Now().Before(m.pausedUntil) {
		return false
	}
	h := strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]"), ".")
	target := m.host
	if target == "" {
		target = DefaultHost
	}
	return h == target
}

func (m *Manager) IsBypassRequest(hdr http.Header, isLocal bool) bool {
	if !isLocal || hdr == nil {
		return false
	}
	got := strings.TrimSpace(hdr.Get(BypassHeaderName))
	if got == "" {
		return false
	}
	m.mu.RLock()
	bypassTok := m.bypassToken
	reloginTok := m.reloginToken
	m.mu.RUnlock()
	if bypassTok != "" && got == bypassTok {
		return true
	}
	if reloginTok != "" && got == reloginTok {
		return true
	}
	return false
}

func (m *Manager) IsLogoutPath(urlPath string) bool {
	p := strings.ToLower(strings.TrimSpace(urlPath))
	if p == "" {
		return false
	}
	switch p {
	case "/logout", "/logout/", "/cas/logout", "/cas/logout/":
		return true
	default:
		return false
	}
}

func (m *Manager) IsLoginPath(urlPath string) bool {
	p := strings.ToLower(strings.TrimSpace(urlPath))
	switch p {
	case "", "/", "/login", "/login/", "/cas/login", "/cas/login/":
		return true
	default:
		return false
	}
}

// MarkBrowserLogout pauses automatic SSO injection for logoutCooldownSec so a
// user-initiated logout in the browser does not immediately log back in.
func (m *Manager) MarkBrowserLogout() int {
	m.mu.Lock()
	sec := m.logoutCooldownSec
	if sec > 0 {
		m.pausedUntil = time.Now().Add(time.Duration(sec) * time.Second)
		m.lastResult = fmt.Sprintf("浏览器已登出，暂停注入 %ds", sec)
	}
	m.mu.Unlock()
	return sec
}

// InjectCookies merges client Cookie headers and overrides managed SSO cookies
// (case-insensitively) without dropping unrelated cookies such as TWFID.
func (m *Manager) InjectCookies(existingCookieHeaders []string) string {
	m.mu.RLock()
	managed := make(map[string]string, len(m.cookies))
	for k, v := range m.cookies {
		if k != "" && v != "" {
			managed[k] = v
		}
	}
	m.mu.RUnlock()

	if len(managed) == 0 {
		var parts []string
		for _, hdr := range existingCookieHeaders {
			for _, item := range strings.Split(hdr, ";") {
				if p := strings.TrimSpace(item); p != "" {
					parts = append(parts, p)
				}
			}
		}
		return strings.Join(parts, "; ")
	}

	var parts []string
	for _, hdr := range existingCookieHeaders {
		for _, item := range strings.Split(hdr, ";") {
			p := strings.TrimSpace(item)
			if p == "" {
				continue
			}
			k, _, ok := strings.Cut(p, "=")
			if !ok {
				parts = append(parts, p)
				continue
			}
			if _, _, dup := findCookieCaseInsensitive(managed, strings.TrimSpace(k)); dup {
				continue
			}
			parts = append(parts, p)
		}
	}
	for k, v := range managed {
		parts = append(parts, k+"="+v)
	}
	return strings.Join(parts, "; ")
}

func isCookieExpiredOrCleared(val string, attrsPart string) bool {
	if strings.TrimSpace(val) == "" {
		return true
	}
	lowerAttrs := strings.ToLower(attrsPart)
	if strings.Contains(lowerAttrs, "max-age=0") || strings.Contains(lowerAttrs, "max-age=-") {
		return true
	}
	for _, part := range strings.Split(attrsPart, ";") {
		p := strings.TrimSpace(part)
		k, v, ok := strings.Cut(p, "=")
		if !ok {
			continue
		}
		kl := strings.ToLower(strings.TrimSpace(k))
		if kl == "max-age" {
			if strings.HasPrefix(strings.TrimSpace(v), "-") || strings.TrimSpace(v) == "0" {
				return true
			}
		}
		if kl == "expires" {
			if t, err := http.ParseTime(strings.TrimSpace(v)); err == nil && time.Now().After(t) {
				return true
			}
		}
	}
	return false
}

// FilterResponseSetCookies strips managed SSO cookies (TGC/CASTGC and any managed
// cookie key) from outgoing Set-Cookie headers so browsers do not persist them.
// Non-empty, non-expired updates refresh the in-memory cookie map.
// Call this AFTER copyResponseHeaders (which already decoded WebVPN _-_ names).
func (m *Manager) FilterResponseSetCookies(hdr http.Header) {
	if hdr == nil {
		return
	}
	rawList := hdr.Values("Set-Cookie")
	if len(rawList) == 0 {
		return
	}

	m.mu.Lock()
	defer m.mu.Unlock()

	kept := make([]string, 0, len(rawList))
	for _, sc := range rawList {
		kvPart := sc
		attrsPart := ""
		if semi := strings.IndexByte(sc, ';'); semi >= 0 {
			kvPart = sc[:semi]
			attrsPart = sc[semi+1:]
		}
		name, val, hasEq := strings.Cut(kvPart, "=")
		nameTrim := strings.TrimSpace(name)
		valTrim := strings.TrimSpace(val)
		if !hasEq || !isManagedCookieName(nameTrim, m.cookies) {
			kept = append(kept, sc)
			continue
		}
		if !isCookieExpiredOrCleared(valTrim, attrsPart) {
			if m.cookies == nil {
				m.cookies = make(map[string]string)
			}
			if oldKey, _, exists := findCookieCaseInsensitive(m.cookies, nameTrim); exists && oldKey != nameTrim {
				delete(m.cookies, oldKey)
			}
			m.cookies[nameTrim] = valTrim
			m.lastSyncTime = time.Now().Format("15:04:05")
		}
	}
	if len(kept) == 0 {
		hdr.Del("Set-Cookie")
	} else {
		hdr["Set-Cookie"] = kept
	}
}

func (m *Manager) IsCASLoginForm(statusCode int, contentType string, body []byte) bool {
	if statusCode != http.StatusOK {
		return false
	}
	ct := strings.ToLower(contentType)
	if ct != "" && !strings.Contains(ct, "text/html") && !strings.Contains(ct, "application/xhtml") {
		return false
	}
	return bytes.Contains(body, []byte(`id="fm1"`)) || bytes.Contains(body, []byte(`id='fm1'`))
}

func (m *Manager) RecordInject() {
	m.injectCount.Add(1)
}

func (m *Manager) MarkExpired() {
	m.mu.Lock()
	m.cookies = make(map[string]string)
	m.lastResult = "SSO 会话已过期，等待重登"
	m.mu.Unlock()
}

// TriggerReloginAndWait triggers a single-flight callback to the Python subplugin
// to re-authenticate against STU CAS and waits up to timeout for fresh cookies.
func (m *Manager) TriggerReloginAndWait(timeout time.Duration) bool {
	ch := make(chan bool, 1)

	m.mu.Lock()
	cbURL := m.reloginURL
	cbToken := m.reloginToken
	if !m.enabled || cbURL == "" {
		m.mu.Unlock()
		return false
	}
	if !m.pausedUntil.IsZero() && time.Now().Before(m.pausedUntil) {
		m.mu.Unlock()
		return false
	}
	if m.loginInProgress {
		m.waiters = append(m.waiters, ch)
		m.mu.Unlock()
		return waitBool(ch, timeout)
	}
	if !m.lastAutoLoginAt.IsZero() && time.Since(m.lastAutoLoginAt) < reloginCooldown {
		has := len(m.cookies) > 0
		m.mu.Unlock()
		return has
	}
	m.loginInProgress = true
	m.waiters = append(m.waiters, ch)
	m.mu.Unlock()

	go m.runReloginCallback(cbURL, cbToken)
	return waitBool(ch, timeout)
}

func waitBool(ch <-chan bool, timeout time.Duration) bool {
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case ok := <-ch:
		return ok
	case <-timer.C:
		return false
	}
}

func (m *Manager) runReloginCallback(cbURL, cbToken string) {
	ok := false
	errMsg := ""
	var newCookies map[string]string
	var newUser string

	defer func() {
		m.mu.Lock()
		m.loginInProgress = false
		if ok && len(newCookies) > 0 {
			m.cookies = newCookies
			if newUser != "" {
				m.username = newUser
			}
			m.lastAutoLoginAt = time.Time{}
			m.lastSyncTime = time.Now().Format("15:04:05")
			m.lastResult = "自动重登成功"
		} else {
			m.lastAutoLoginAt = time.Now()
			if errMsg != "" {
				m.lastResult = "自动重登失败: " + errMsg
			} else {
				m.lastResult = "自动重登失败"
			}
		}
		waiters := m.waiters
		m.waiters = nil
		m.mu.Unlock()

		if ok {
			m.reloginOK.Add(1)
		} else {
			m.reloginFail.Add(1)
		}
		for _, ch := range waiters {
			select {
			case ch <- ok:
			default:
			}
			close(ch)
		}
	}()

	u, err := url.Parse(cbURL)
	if err != nil || u.Scheme == "" || u.Host == "" {
		errMsg = "回调地址无效"
		return
	}

	payload, _ := json.Marshal(map[string]any{"reason": "expired"})
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, cbURL, bytes.NewReader(payload))
	if err != nil {
		errMsg = err.Error()
		return
	}
	req.Header.Set("Content-Type", "application/json")
	if cbToken != "" {
		req.Header.Set("X-Control-Token", cbToken)
	}

	client := &http.Client{
		Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true},
		Timeout:   12 * time.Second,
	}
	resp, err := client.Do(req)
	if err != nil {
		errMsg = err.Error()
		log.Printf("[SSO] 自动重登回调请求失败: %v", err)
		return
	}
	defer resp.Body.Close()

	var out struct {
		OK       bool              `json:"ok"`
		Username string            `json:"username"`
		Cookies  map[string]string `json:"cookies"`
		Error    string            `json:"error"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 32*1024)).Decode(&out); err != nil {
		errMsg = fmt.Sprintf("响应解析失败 (HTTP %d)", resp.StatusCode)
		return
	}
	if resp.StatusCode != http.StatusOK || !out.OK {
		if out.Error != "" {
			errMsg = out.Error
		} else {
			errMsg = fmt.Sprintf("HTTP %d", resp.StatusCode)
		}
		log.Printf("[SSO] 自动重登失败: %s", errMsg)
		return
	}
	cleaned := normalizeCookies(out.Cookies)
	if len(cleaned) == 0 {
		errMsg = "未返回有效 SSO Cookie"
		return
	}
	newCookies = cleaned
	newUser = strings.TrimSpace(out.Username)
	ok = true
	log.Printf("[SSO] 自动重登成功并更新内存会话 (%s)", newUser)
}
