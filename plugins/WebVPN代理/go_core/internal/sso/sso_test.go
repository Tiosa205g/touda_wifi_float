package sso

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func boolPtr(v bool) *bool    { return &v }
func intPtr(v int) *int       { return &v }
func strPtr(v string) *string { return &v }

func TestManagerBasicInjectionAndMasking(t *testing.T) {
	m := NewManager("tok-123")
	m.Update(UpdateRequest{
		Enabled:         boolPtr(true),
		Username:        strPtr("24yyxie3"),
		Cookies:         map[string]string{"TGC": "TGT-1234567890abcdef"},
		ReplaceCookies:  true,
		AllowLAN:        boolPtr(false),
		DirectIntercept: boolPtr(true),
	})

	if !m.ShouldInject("sso.stu.edu.cn", true) {
		t.Fatal("expected local inject for sso.stu.edu.cn")
	}
	if m.ShouldInject("sso.stu.edu.cn", false) {
		t.Fatal("expected LAN inject blocked when allow_lan=false")
	}
	if !m.ShouldInterceptDirect("sso.stu.edu.cn", true) {
		t.Fatal("expected local direct intercept enabled")
	}
	if m.ShouldInject("other.stu.edu.cn", true) {
		t.Fatal("should not inject for unrelated host")
	}

	snap := m.Snapshot()
	if !snap.HasSession || snap.Username != "24yyxie3" {
		t.Fatalf("unexpected snapshot: %+v", snap)
	}
	if strings.Contains(snap.MaskedTGC, "1234567890") {
		t.Fatalf("masked TGC leaked plaintext value: %q", snap.MaskedTGC)
	}
	if snap.MaskedTGC != "TGT-****cdef" {
		t.Fatalf("unexpected masked TGC: %q", snap.MaskedTGC)
	}

	merged := m.InjectCookies([]string{"tgc=old_bad_value; TWFID=keep_twfid", "other=1"})
	if strings.Contains(merged, "old_bad_value") {
		t.Fatalf("expected old TGC replaced, got: %q", merged)
	}
	if !strings.Contains(merged, "TWFID=keep_twfid") || !strings.Contains(merged, "other=1") || !strings.Contains(merged, "TGC=TGT-1234567890abcdef") {
		t.Fatalf("missing expected cookies in merged header: %q", merged)
	}

	// FilterResponseSetCookies should strip TGC/CASTGC and refresh in-memory value
	hdr := make(http.Header)
	hdr.Add("Set-Cookie", "TGC=TGT-9999999999newval; Path=/; HttpOnly")
	hdr.Add("Set-Cookie", "CASTGC=TGT-castgcval; Path=/")
	hdr.Add("Set-Cookie", "JSESSIONID=keepjs; Path=/")
	m.FilterResponseSetCookies(hdr)
	rem := hdr.Values("Set-Cookie")
	if len(rem) != 1 || !strings.HasPrefix(rem[0], "JSESSIONID=keepjs") {
		t.Fatalf("expected only JSESSIONID kept, got: %v", rem)
	}
	if got := m.InjectCookies(nil); !strings.Contains(got, "TGT-9999999999newval") {
		t.Fatalf("expected refreshed TGC in memory, got: %q", got)
	}

	// Expired Set-Cookie should be stripped without wiping managed cookie
	hdr2 := make(http.Header)
	hdr2.Add("Set-Cookie", "TGC=; Max-Age=0; Path=/")
	m.FilterResponseSetCookies(hdr2)
	if len(hdr2.Values("Set-Cookie")) != 0 {
		t.Fatalf("expected expired TGC stripped, got: %v", hdr2.Values("Set-Cookie"))
	}
}

func TestManagerBypassLogoutAndRelogin(t *testing.T) {
	var hits atomic.Int32
	cb := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Control-Token") != "cb-secret" {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		hits.Add(1)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":       true,
			"username": "alice",
			"cookies":  map[string]string{"TGC": "TGT-fresh00001234"},
		})
	}))
	defer cb.Close()

	m := NewManager("main-bypass")
	m.Update(UpdateRequest{
		Enabled:           boolPtr(true),
		LogoutCooldownSec: intPtr(60),
		ReloginURL:        strPtr(cb.URL),
		ReloginToken:      strPtr("cb-secret"),
	})

	h := make(http.Header)
	h.Set(BypassHeaderName, "main-bypass")
	if !m.IsBypassRequest(h, true) {
		t.Fatal("expected local bypass token accepted")
	}
	if m.IsBypassRequest(h, false) {
		t.Fatal("expected non-local bypass rejected")
	}

	if ok := m.TriggerReloginAndWait(3 * time.Second); !ok {
		t.Fatal("expected relogin callback to succeed")
	}
	if hits.Load() != 1 {
		t.Fatalf("expected 1 callback hit, got %d", hits.Load())
	}
	if !m.HasCookies() || m.Snapshot().Username != "alice" {
		t.Fatalf("unexpected state after relogin: %+v", m.Snapshot())
	}

	// Browser logout pauses injection and blocks relogin
	sec := m.MarkBrowserLogout()
	if sec != 60 || !m.IsPaused() || m.ShouldInject("sso.stu.edu.cn", true) {
		t.Fatalf("expected paused after logout, sec=%d paused=%v", sec, m.IsPaused())
	}
	if m.TriggerReloginAndWait(200 * time.Millisecond) {
		t.Fatal("should not relogin while paused after logout")
	}

	// Resume clears pause
	m.Update(UpdateRequest{Resume: true})
	if m.IsPaused() || !m.ShouldInject("sso.stu.edu.cn", true) {
		t.Fatal("expected injection resumed")
	}

	// Clear disables cleanly
	m.Clear(true)
	if m.HasCookies() || m.ShouldInject("sso.stu.edu.cn", true) {
		t.Fatal("expected cleared and disabled")
	}
}
