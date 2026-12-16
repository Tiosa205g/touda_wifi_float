package control

import (
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"

	"stu-webvpn4all/internal/config"
)

const (
	DefaultPanelPassword = "123456"
	panelSessionCookie   = "stu_webvpn_session"
	pbkdf2Iterations     = 100000
	sessionTTL           = 24 * time.Hour
	maxLoginFailures     = 5
	loginLockDuration    = 30 * time.Second
)

type loginFailState struct {
	count       int
	lockedUntil time.Time
}

func hashPanelPassword(plain string) (string, error) {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	dk, err := pbkdf2.Key(sha256.New, plain, salt, pbkdf2Iterations, 32)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("pbkdf2-sha256$%d$%s$%s", pbkdf2Iterations, hex.EncodeToString(salt), hex.EncodeToString(dk)), nil
}

func verifyPanelPasswordHash(plain, encoded string) bool {
	parts := strings.Split(encoded, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2-sha256" {
		return false
	}
	iter, err := strconv.Atoi(parts[1])
	if err != nil || iter < 10000 || iter > 2000000 {
		return false
	}
	salt, err := hex.DecodeString(parts[2])
	if err != nil || len(salt) == 0 {
		return false
	}
	want, err := hex.DecodeString(parts[3])
	if err != nil || len(want) == 0 {
		return false
	}
	got, err := pbkdf2.Key(sha256.New, plain, salt, iter, len(want))
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(got, want) == 1
}

func remoteClientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(strings.TrimSpace(r.RemoteAddr))
	if err != nil {
		host = strings.TrimSpace(r.RemoteAddr)
	}
	return strings.Trim(host, "[]")
}

func (s *Server) verifyPanelPassword(plain string) bool {
	if s.hooks.PanelPasswordOverride != "" {
		return subtle.ConstantTimeCompare([]byte(plain), []byte(s.hooks.PanelPasswordOverride)) == 1
	}
	cfg := s.store.Get()
	if cfg.PanelPasswordHash != "" {
		return verifyPanelPasswordHash(plain, cfg.PanelPasswordHash)
	}
	return subtle.ConstantTimeCompare([]byte(plain), []byte(DefaultPanelPassword)) == 1
}

func (s *Server) IsUsingDefaultPanelPassword() bool {
	if s.hooks.PanelPasswordOverride != "" {
		return subtle.ConstantTimeCompare([]byte(s.hooks.PanelPasswordOverride), []byte(DefaultPanelPassword)) == 1
	}
	return strings.TrimSpace(s.store.Get().PanelPasswordHash) == ""
}

func (s *Server) hasValidControlToken(r *http.Request) bool {
	if s.hooks.ControlToken == "" {
		return false
	}
	tok := r.Header.Get("X-Control-Token")
	return subtle.ConstantTimeCompare([]byte(tok), []byte(s.hooks.ControlToken)) == 1
}

func (s *Server) createSession() (string, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	tok := hex.EncodeToString(buf)
	now := time.Now()

	s.authMu.Lock()
	if s.sessions == nil {
		s.sessions = make(map[string]time.Time)
	}
	for k, exp := range s.sessions {
		if now.After(exp) {
			delete(s.sessions, k)
		}
	}
	s.sessions[tok] = now.Add(sessionTTL)
	s.authMu.Unlock()
	return tok, nil
}

func (s *Server) hasValidSession(r *http.Request) bool {
	c, err := r.Cookie(panelSessionCookie)
	if err != nil || strings.TrimSpace(c.Value) == "" {
		return false
	}
	now := time.Now()
	s.authMu.Lock()
	defer s.authMu.Unlock()
	exp, ok := s.sessions[c.Value]
	if !ok {
		return false
	}
	if now.After(exp) {
		delete(s.sessions, c.Value)
		return false
	}
	return true
}

func (s *Server) revokeSession(token string) {
	if token == "" {
		return
	}
	s.authMu.Lock()
	delete(s.sessions, token)
	s.authMu.Unlock()
}

func (s *Server) clearAllSessions() {
	s.authMu.Lock()
	s.sessions = make(map[string]time.Time)
	s.authMu.Unlock()
}

func setSessionCookie(w http.ResponseWriter, token string) {
	http.SetCookie(w, &http.Cookie{
		Name:     panelSessionCookie,
		Value:    token,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteStrictMode,
		MaxAge:   int(sessionTTL.Seconds()),
	})
}

func clearSessionCookie(w http.ResponseWriter) {
	http.SetCookie(w, &http.Cookie{
		Name:     panelSessionCookie,
		Value:    "",
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteStrictMode,
		MaxAge:   -1,
	})
}

func (s *Server) canManageRequest(r *http.Request) bool {
	if isLoopbackRequest(r) {
		return true
	}
	return s.hooks.Standalone && (s.hasValidSession(r) || s.hasValidControlToken(r))
}

func (s *Server) requireStandaloneReadAuth(w http.ResponseWriter, r *http.Request) bool {
	if !s.hooks.Standalone || isLoopbackRequest(r) {
		return true
	}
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

func (s *Server) handlePanelLogin(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "Method not allowed"})
		return
	}
	var req struct {
		Password string `json:"password"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}

	clientIP := remoteClientIP(r)
	now := time.Now()
	s.authMu.Lock()
	if s.loginFails == nil {
		s.loginFails = make(map[string]loginFailState)
	}
	st := s.loginFails[clientIP]
	if !st.lockedUntil.IsZero() && now.Before(st.lockedUntil) {
		waitSec := int(time.Until(st.lockedUntil).Seconds()) + 1
		s.authMu.Unlock()
		writeJSON(w, http.StatusTooManyRequests, map[string]any{
			"error": fmt.Sprintf("密码尝试次数过多，请 %d 秒后重试", waitSec),
		})
		return
	}
	s.authMu.Unlock()

	if !s.verifyPanelPassword(req.Password) {
		s.authMu.Lock()
		st = s.loginFails[clientIP]
		if !st.lockedUntil.IsZero() && now.After(st.lockedUntil) {
			st = loginFailState{}
		}
		st.count++
		if st.count >= maxLoginFailures {
			st.lockedUntil = now.Add(loginLockDuration)
			st.count = 0
		}
		s.loginFails[clientIP] = st
		s.authMu.Unlock()
		writeJSON(w, http.StatusUnauthorized, map[string]any{
			"error":         "面板密码错误",
			"auth_required": true,
		})
		return
	}

	s.authMu.Lock()
	delete(s.loginFails, clientIP)
	s.authMu.Unlock()

	tok, err := s.createSession()
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "创建登录会话失败"})
		return
	}
	setSessionCookie(w, tok)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handlePanelLogout(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "Method not allowed"})
		return
	}
	if c, err := r.Cookie(panelSessionCookie); err == nil {
		s.revokeSession(c.Value)
	}
	clearSessionCookie(w)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handlePanelPassword(w http.ResponseWriter, r *http.Request) {
	if !s.requireLocalPost(w, r) {
		return
	}
	if !s.hooks.Standalone {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "仅独立运行模式支持面板密码设置"})
		return
	}
	if s.hooks.PanelPasswordOverride != "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{
			"error": "当前密码由启动参数 --panel-password 或环境变量 WEBVPN_PANEL_PASSWORD 指定，请修改启动配置后再重启",
		})
		return
	}
	var req struct {
		CurrentPassword string `json:"current_password"`
		NewPassword     string `json:"new_password"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "无效请求体"})
		return
	}
	newPwd := strings.TrimSpace(req.NewPassword)
	if len(newPwd) < 4 {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "新密码长度至少为 4 位"})
		return
	}
	if !isLoopbackRequest(r) || req.CurrentPassword != "" {
		if !s.verifyPanelPassword(req.CurrentPassword) {
			writeJSON(w, http.StatusForbidden, map[string]string{"error": "当前密码不正确"})
			return
		}
	}
	hash, err := hashPanelPassword(newPwd)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": "生成密码哈希失败"})
		return
	}
	if err := s.store.Update(func(c *config.Config) {
		c.PanelPasswordHash = hash
	}); err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	s.clearAllSessions()
	if !isLoopbackRequest(r) {
		if tok, err := s.createSession(); err == nil {
			setSessionCookie(w, tok)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}
