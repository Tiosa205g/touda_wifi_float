package proxy

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/sso"
	"stu-webvpn4all/internal/traffic"
)

func bPtr(v bool) *bool    { return &v }
func iPtr(v int) *int      { return &v }
func sPtr(v string) *string { return &v }

func TestProxySSOWebVPNInjectRetryLogoutAndFilter(t *testing.T) {
	var upstreamHits atomic.Int32
	var lastCookie string
	var lastBypassHdr string
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := upstreamHits.Add(1)
		lastCookie = r.Header.Get("Cookie")
		lastBypassHdr = r.Header.Get(sso.BypassHeaderName)

		if r.URL.Path == "/logout" {
			_, _ = io.WriteString(w, "LOGOUT_OK")
			return
		}
		if strings.Contains(lastCookie, "TGC=TGT-stale00001111") && n == 1 {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = io.WriteString(w, `<html><form id="fm1"><input name="username"></form></html>`)
			return
		}
		if strings.Contains(lastCookie, "TGC=TGT-fresh00009999") {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			w.Header().Add("Set-Cookie", "TGC_-_sso.stu.edu.cn=TGT-rotated00002222; Path=/")
			w.Header().Add("Set-Cookie", "JSESSIONID_-_sso.stu.edu.cn=js_ok; Path=/")
			_, _ = io.WriteString(w, `<html><body>SSO_AUTHENTICATED</body></html>`)
			return
		}
		_, _ = io.WriteString(w, "RAW_PASS:"+lastCookie)
	}))
	defer mockWebVPN.Close()
	u, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(u.Port(), "%d", &mockPort)

	var reloginHits atomic.Int32
	reloginSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reloginHits.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":       true,
			"username": "bob",
			"cookies":  map[string]string{"TGC": "TGT-fresh00009999"},
		})
	}))
	defer reloginSrv.Close()

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("twfid_for_sso_test")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.KeepaliveInterval = 0
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	ssoMgr := sso.NewManager("bypass-tok")
	ssoMgr.Update(sso.UpdateRequest{
		Enabled:           bPtr(true),
		Username:          sPtr("bob"),
		Cookies:           map[string]string{"TGC": "TGT-stale00001111"},
		ReplaceCookies:    true,
		DirectIntercept:   bPtr(true),
		AllowLAN:          bPtr(false),
		LogoutCooldownSec: iPtr(90),
		ReloginURL:        sPtr(reloginSrv.URL),
		ReloginToken:      sPtr("cb-tok"),
	})
	srv.SetSSOManager(ssoMgr)

	// 1. Stale TGC triggers form#fm1 -> relogin callback -> transparent retry succeeds, TGC stripped from Set-Cookie
	req := httptest.NewRequest(http.MethodGet, "https://sso.stu.edu.cn/login", nil)
	req.Host = "sso.stu.edu.cn"
	req.Header.Set("Cookie", "client_tgc=1")
	rr := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rr, req, store.Get(), "https", "sso.stu.edu.cn", 443, true)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "SSO_AUTHENTICATED") {
		t.Fatalf("expected relogin retry to succeed, status=%d body=%s", rr.Code, rr.Body.String())
	}
	if reloginHits.Load() != 1 {
		t.Fatalf("expected 1 relogin hit, got %d", reloginHits.Load())
	}
	if !strings.Contains(lastCookie, "TWFID=twfid_for_sso_test") || !strings.Contains(lastCookie, "TGC=TGT-fresh00009999") {
		t.Fatalf("expected both TWFID and fresh TGC injected, got %q", lastCookie)
	}
	for _, sc := range rr.Header().Values("Set-Cookie") {
		if strings.HasPrefix(sc, "TGC=") || strings.HasPrefix(sc, "CASTGC=") {
			t.Fatalf("browser should never receive TGC Set-Cookie, got %q", sc)
		}
	}
	if !strings.Contains(strings.Join(rr.Header().Values("Set-Cookie"), ";"), "JSESSIONID=js_ok") {
		t.Fatalf("expected unrelated Set-Cookie preserved, got %v", rr.Header().Values("Set-Cookie"))
	}

	// 2. Non-local request with allow_lan=false must NOT inject SSO cookie
	reqLAN := httptest.NewRequest(http.MethodGet, "https://sso.stu.edu.cn/login", nil)
	reqLAN.Host = "sso.stu.edu.cn"
	rrLAN := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rrLAN, reqLAN, store.Get(), "https", "sso.stu.edu.cn", 443, false)
	if strings.Contains(rrLAN.Body.String(), "TGT-") {
		t.Fatalf("LAN client must not receive SSO cookie when allow_lan=false: %s", rrLAN.Body.String())
	}

	// 3. Bypass header skips injection and is stripped before reaching upstream
	reqBP := httptest.NewRequest(http.MethodGet, "https://sso.stu.edu.cn/login", nil)
	reqBP.Host = "sso.stu.edu.cn"
	reqBP.Header.Set(sso.BypassHeaderName, "bypass-tok")
	rrBP := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rrBP, reqBP, store.Get(), "https", "sso.stu.edu.cn", 443, true)
	if lastBypassHdr != "" {
		t.Fatalf("bypass header leaked to upstream: %q", lastBypassHdr)
	}
	if strings.Contains(rrBP.Body.String(), "TGT-") {
		t.Fatalf("bypass request should not inject SSO cookie: %s", rrBP.Body.String())
	}

	// 4. Browser /logout pauses injection and forwards without TGC
	reqOut := httptest.NewRequest(http.MethodGet, "https://sso.stu.edu.cn/logout", nil)
	reqOut.Host = "sso.stu.edu.cn"
	rrOut := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rrOut, reqOut, store.Get(), "https", "sso.stu.edu.cn", 443, true)
	if !ssoMgr.IsPaused() {
		t.Fatal("expected SSO paused after browser /logout")
	}
	if strings.Contains(lastCookie, "TGT-") {
		t.Fatalf("logout request should not inject shared TGC, got %q", lastCookie)
	}
}

func TestProxySSODirectModeInjectAndFilter(t *testing.T) {
	var seenCookie string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seenCookie = r.Header.Get("Cookie")
		w.Header().Add("Set-Cookie", "TGC=TGT-directnew00001; Path=/")
		w.Header().Add("Set-Cookie", "other=ok; Path=/")
		_, _ = io.WriteString(w, "DIRECT_SSO_OK")
	}))
	defer upstream.Close()
	u, _ := url.Parse(upstream.URL)
	var upPort int
	_, _ = fmt.Sscanf(u.Port(), "%d", &upPort)

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) { c.Mode = config.ModeDirect })
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	ssoMgr := sso.NewManager("bypass")
	ssoMgr.Update(sso.UpdateRequest{
		Enabled:         bPtr(true),
		Host:            sPtr("127.0.0.1"),
		Cookies:         map[string]string{"TGC": "TGT-direct00001234"},
		ReplaceCookies:  true,
		DirectIntercept: bPtr(true),
		AllowLAN:        bPtr(false),
	})
	srv.SetSSOManager(ssoMgr)

	req := httptest.NewRequest(http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/login", upPort), nil)
	rr := httptest.NewRecorder()
	srv.forwardDirectWithClient(rr, req, "http", "127.0.0.1", upPort, true)
	if rr.Code != http.StatusOK || rr.Body.String() != "DIRECT_SSO_OK" {
		t.Fatalf("unexpected direct SSO response: %d %s", rr.Code, rr.Body.String())
	}
	if !strings.Contains(seenCookie, "TGC=TGT-direct00001234") {
		t.Fatalf("expected direct mode SSO injection, got %q", seenCookie)
	}
	for _, sc := range rr.Header().Values("Set-Cookie") {
		if strings.HasPrefix(sc, "TGC=") {
			t.Fatalf("direct mode must strip TGC Set-Cookie, got %q", sc)
		}
	}

	// With allow_lan=true, non-local client receives SSO cookie
	ssoMgr.Update(sso.UpdateRequest{AllowLAN: bPtr(true)})
	seenCookie = ""
	rr2 := httptest.NewRecorder()
	srv.forwardDirectWithClient(rr2, req, "http", "127.0.0.1", upPort, false)
	if !strings.Contains(seenCookie, "TGC=TGT-directnew00001") {
		t.Fatalf("expected refreshed SSO cookie injected for LAN when allow_lan=true, got %q", seenCookie)
	}
}
