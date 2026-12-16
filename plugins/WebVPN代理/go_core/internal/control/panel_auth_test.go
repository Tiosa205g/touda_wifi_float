package control

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/traffic"
)

func newTestControlServer(t *testing.T, hooks Hooks) (*Server, http.Handler) {
	t.Helper()
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.ControlPort = 18119
		c.ProxyPort = 18118
		c.Mode = config.ModeCampus
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	tracker := traffic.NewTracker()
	authMgr := auth.NewManager(store, nil)
	srv := NewServer(store, caMgr, authMgr, nil, tracker, hooks)
	return srv, srv.Handler()
}

func doRemoteReq(h http.Handler, method, target, remoteAddr, body string, cookies ...*http.Cookie) *httptest.ResponseRecorder {
	var rBody *bytes.Buffer
	if body != "" {
		rBody = bytes.NewBufferString(body)
	} else {
		rBody = bytes.NewBuffer(nil)
	}
	req := httptest.NewRequest(method, target, rBody)
	req.RemoteAddr = remoteAddr
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	for _, c := range cookies {
		req.AddCookie(c)
	}
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, req)
	return rr
}

func TestPanelPasswordHashAndVerify(t *testing.T) {
	hash, err := hashPanelPassword("my-secret-99")
	if err != nil {
		t.Fatalf("hashPanelPassword: %v", err)
	}
	if !strings.HasPrefix(hash, "pbkdf2-sha256$") {
		t.Fatalf("unexpected hash format: %s", hash)
	}
	if !verifyPanelPasswordHash("my-secret-99", hash) {
		t.Fatalf("expected password verification to succeed")
	}
	if verifyPanelPasswordHash("wrong-password", hash) {
		t.Fatalf("expected wrong password to fail")
	}
	if verifyPanelPasswordHash("my-secret-99", "invalid-format") {
		t.Fatalf("expected invalid format to fail")
	}
}

func TestPanelAuthStandaloneRemoteFlow(t *testing.T) {
	srv, h := newTestControlServer(t, Hooks{
		Standalone: true,
		Capabilities: Capabilities{
			Tun:         false,
			SystemProxy: false,
			WinHTTP:     false,
			CAInstall:   false,
		},
		Version: "v1.0.0-test",
	})
	if !srv.IsUsingDefaultPanelPassword() {
		t.Fatalf("expected default password initially")
	}

	remoteA := "192.168.1.50:12345"
	remoteB := "192.168.1.51:12345"

	// 1. Public endpoints remain accessible without password
	for _, path := range []string{"/ca.crt", "/proxy.pac"} {
		rr := doRemoteReq(h, http.MethodGet, path, remoteA, "")
		if rr.Code != http.StatusOK {
			t.Fatalf("GET %s expected 200, got %d", path, rr.Code)
		}
	}

	// 2. Protected endpoints return 401 auth_required for unauthenticated remote
	for _, tc := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodGet, "/status", ""},
		{http.MethodGet, "/traffic", ""},
		{http.MethodGet, "/logs", ""},
		{http.MethodPost, "/twfid", `{"twfid":"0123456789abcdef"}`},
	} {
		rr := doRemoteReq(h, tc.method, tc.path, remoteA, tc.body)
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("%s %s expected 401, got %d (%s)", tc.method, tc.path, rr.Code, rr.Body.String())
		}
		var resp map[string]any
		if err := json.Unmarshal(rr.Body.Bytes(), &resp); err != nil || resp["auth_required"] != true {
			t.Fatalf("%s %s expected auth_required=true, got %s", tc.method, tc.path, rr.Body.String())
		}
	}

	// 3. Rate limit: 5 wrong attempts lock the 6th with 429
	for i := 0; i < maxLoginFailures; i++ {
		rr := doRemoteReq(h, http.MethodPost, "/panel/login", remoteA, `{"password":"wrong"}`)
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("wrong attempt %d expected 401, got %d", i+1, rr.Code)
		}
	}
	rrLocked := doRemoteReq(h, http.MethodPost, "/panel/login", remoteA, `{"password":"123456"}`)
	if rrLocked.Code != http.StatusTooManyRequests {
		t.Fatalf("6th attempt expected 429, got %d", rrLocked.Code)
	}

	// 4. Valid login from remoteB with default password 123456
	rrLogin := doRemoteReq(h, http.MethodPost, "/panel/login", remoteB, `{"password":"123456"}`)
	if rrLogin.Code != http.StatusOK {
		t.Fatalf("login expected 200, got %d (%s)", rrLogin.Code, rrLogin.Body.String())
	}
	var sessionCookie *http.Cookie
	for _, c := range rrLogin.Result().Cookies() {
		if c.Name == panelSessionCookie {
			sessionCookie = c
		}
	}
	if sessionCookie == nil || !sessionCookie.HttpOnly || sessionCookie.SameSite != http.SameSiteStrictMode {
		t.Fatalf("unexpected session cookie: %+v", sessionCookie)
	}

	// 5. Authenticated remote can access /status (without leaking hash) and mutate /twfid, /mode, /settings
	rrStatus := doRemoteReq(h, http.MethodGet, "/status", remoteB, "", sessionCookie)
	if rrStatus.Code != http.StatusOK {
		t.Fatalf("GET /status expected 200, got %d", rrStatus.Code)
	}
	var st map[string]any
	if err := json.Unmarshal(rrStatus.Body.Bytes(), &st); err != nil {
		t.Fatalf("decode /status: %v", err)
	}
	if st["can_manage"] != true || st["standalone"] != true {
		t.Fatalf("expected can_manage=true and standalone=true, got %+v", st)
	}
	cfgMap, _ := st["config"].(map[string]any)
	if _, leaked := cfgMap["panel_password_hash"]; leaked {
		t.Fatalf("panel_password_hash must not be exposed in /status")
	}
	panelAuth, _ := st["panel_auth"].(map[string]any)
	if panelAuth["using_default"] != true || panelAuth["authenticated"] != true {
		t.Fatalf("unexpected panel_auth: %+v", panelAuth)
	}

	rrTwfid := doRemoteReq(h, http.MethodPost, "/twfid", remoteB, `{"twfid":"0123456789abcdef"}`, sessionCookie)
	if rrTwfid.Code != http.StatusOK {
		t.Fatalf("POST /twfid expected 200, got %d (%s)", rrTwfid.Code, rrTwfid.Body.String())
	}
	rrMode := doRemoteReq(h, http.MethodPost, "/mode", remoteB, `{"mode":"all"}`, sessionCookie)
	if rrMode.Code != http.StatusOK {
		t.Fatalf("POST /mode expected 200, got %d", rrMode.Code)
	}
	rrSet := doRemoteReq(h, http.MethodPost, "/settings", remoteB, `{"direct_passthrough":false}`, sessionCookie)
	if rrSet.Code != http.StatusOK {
		t.Fatalf("POST /settings expected 200, got %d", rrSet.Code)
	}

	// 6. Change password via /panel/password -> old cookie invalidated, new cookie issued & works
	rrPwd := doRemoteReq(h, http.MethodPost, "/panel/password", remoteB, `{"current_password":"123456","new_password":"newpass99"}`, sessionCookie)
	if rrPwd.Code != http.StatusOK {
		t.Fatalf("POST /panel/password expected 200, got %d (%s)", rrPwd.Code, rrPwd.Body.String())
	}
	if srv.IsUsingDefaultPanelPassword() {
		t.Fatalf("expected IsUsingDefaultPanelPassword=false after password change")
	}
	rrOld := doRemoteReq(h, http.MethodGet, "/status", remoteB, "", sessionCookie)
	if rrOld.Code != http.StatusUnauthorized {
		t.Fatalf("old session cookie expected 401 after password change, got %d", rrOld.Code)
	}

	var newCookie *http.Cookie
	for _, c := range rrPwd.Result().Cookies() {
		if c.Name == panelSessionCookie {
			newCookie = c
		}
	}
	if newCookie == nil {
		t.Fatalf("expected refreshed session cookie after remote password change")
	}
	rrNew := doRemoteReq(h, http.MethodGet, "/status", remoteB, "", newCookie)
	if rrNew.Code != http.StatusOK {
		t.Fatalf("new session cookie expected 200, got %d", rrNew.Code)
	}
	var st2 map[string]any
	_ = json.Unmarshal(rrNew.Body.Bytes(), &st2)
	cfgMap2, _ := st2["config"].(map[string]any)
	if _, leaked := cfgMap2["panel_password_hash"]; leaked {
		t.Fatalf("panel_password_hash leaked after password set")
	}
	panelAuth2, _ := st2["panel_auth"].(map[string]any)
	if panelAuth2["using_default"] != false {
		t.Fatalf("expected using_default=false, got %+v", panelAuth2)
	}

	// 7. Logout invalidates cookie
	rrOut := doRemoteReq(h, http.MethodPost, "/panel/logout", remoteB, `{}`, newCookie)
	if rrOut.Code != http.StatusOK {
		t.Fatalf("POST /panel/logout expected 200, got %d", rrOut.Code)
	}
	rrAfterOut := doRemoteReq(h, http.MethodGet, "/status", remoteB, "", newCookie)
	if rrAfterOut.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 after logout, got %d", rrAfterOut.Code)
	}
}

func TestPanelAuthStandaloneLoopbackAndOverride(t *testing.T) {
	_, h := newTestControlServer(t, Hooks{
		Standalone:            true,
		PanelPasswordOverride: "cli-pass-88",
	})

	// Loopback is passwordless
	rr := doRemoteReq(h, http.MethodGet, "/status", "127.0.0.1:54321", "")
	if rr.Code != http.StatusOK {
		t.Fatalf("loopback GET /status expected 200, got %d", rr.Code)
	}
	rrTwfid := doRemoteReq(h, http.MethodPost, "/twfid", "127.0.0.1:54321", `{"twfid":"abcdef0123456789"}`)
	if rrTwfid.Code != http.StatusOK {
		t.Fatalf("loopback POST /twfid expected 200, got %d", rrTwfid.Code)
	}

	// Override blocks /panel/password and uses override password
	rrPwd := doRemoteReq(h, http.MethodPost, "/panel/password", "127.0.0.1:54321", `{"new_password":"otherpass"}`)
	if rrPwd.Code != http.StatusBadRequest {
		t.Fatalf("POST /panel/password with override expected 400, got %d", rrPwd.Code)
	}
	rrBad := doRemoteReq(h, http.MethodPost, "/panel/login", "10.0.0.2:54321", `{"password":"123456"}`)
	if rrBad.Code != http.StatusUnauthorized {
		t.Fatalf("default password should fail when override is set, got %d", rrBad.Code)
	}
	rrOk := doRemoteReq(h, http.MethodPost, "/panel/login", "10.0.0.2:54321", `{"password":"cli-pass-88"}`)
	if rrOk.Code != http.StatusOK {
		t.Fatalf("override password should succeed, got %d", rrOk.Code)
	}
}

func TestPanelAuthPluginModeUnchanged(t *testing.T) {
	_, h := newTestControlServer(t, Hooks{
		Standalone: false,
	})
	remote := "192.168.1.99:55555"

	rrStatus := doRemoteReq(h, http.MethodGet, "/status", remote, "")
	if rrStatus.Code != http.StatusOK {
		t.Fatalf("plugin mode remote GET /status expected 200, got %d", rrStatus.Code)
	}
	rrTwfid := doRemoteReq(h, http.MethodPost, "/twfid", remote, `{"twfid":"0123456789abcdef"}`)
	if rrTwfid.Code != http.StatusForbidden {
		t.Fatalf("plugin mode remote POST /twfid expected 403, got %d", rrTwfid.Code)
	}
}
