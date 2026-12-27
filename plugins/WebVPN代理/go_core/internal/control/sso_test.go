package control

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/sso"
	"stu-webvpn4all/internal/traffic"
)

func TestControlSSOEndpointsAndAuth(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.ControlPort = 0
		c.ProxyPort = 18118
		c.Mode = config.ModeDirect
		c.DirectPassthrough = true
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), nil, traffic.NewTracker(), Hooks{
		ControlToken: "secret-token",
	})
	ssoMgr := sso.NewManager("secret-token")
	srv.SetSSOManager(ssoMgr)
	if err := srv.Start(); err != nil {
		t.Fatalf("control.Start: %v", err)
	}
	defer srv.Stop()

	base := "http://" + srv.ListenAddr()

	// Missing control token -> 403
	reqBad, _ := http.NewRequest(http.MethodPost, base+"/sso/sync", bytes.NewBufferString(`{"enabled":true}`))
	respBad, err := http.DefaultClient.Do(reqBad)
	if err != nil {
		t.Fatalf("POST /sso/sync without token: %v", err)
	}
	respBad.Body.Close()
	if respBad.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 without token, got %d", respBad.StatusCode)
	}

	// Valid sync -> 200 and masked status in /status
	payload := `{"enabled":true,"host":"sso.stu.edu.cn","username":"u1","cookies":{"TGC":"TGT-secretvalue9876"},"replace_cookies":true,"direct_intercept":true}`
	reqOK, _ := http.NewRequest(http.MethodPost, base+"/sso/sync", bytes.NewBufferString(payload))
	reqOK.Header.Set("Content-Type", "application/json")
	reqOK.Header.Set("X-Control-Token", "secret-token")
	respOK, err := http.DefaultClient.Do(reqOK)
	if err != nil {
		t.Fatalf("POST /sso/sync: %v", err)
	}
	respOK.Body.Close()
	if respOK.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", respOK.StatusCode)
	}

	// /status must never expose plaintext TGC
	respSt, err := http.Get(base + "/status")
	if err != nil {
		t.Fatalf("GET /status: %v", err)
	}
	rawSt, _ := io.ReadAll(respSt.Body)
	respSt.Body.Close()
	if strings.Contains(string(rawSt), "secretvalue9876") {
		t.Fatalf("/status leaked plaintext TGC: %s", string(rawSt))
	}
	var st map[string]any
	_ = json.Unmarshal(rawSt, &st)
	ssoMap, _ := st["sso"].(map[string]any)
	if ssoMap["enabled"] != true || ssoMap["has_session"] != true || ssoMap["masked_tgc"] != "TGT-****9876" {
		t.Fatalf("unexpected sso status: %+v", ssoMap)
	}

	// Direct-mode PAC should route sso.stu.edu.cn to proxy
	respPAC, err := http.Get(base + "/proxy.pac")
	if err != nil {
		t.Fatalf("GET /proxy.pac: %v", err)
	}
	pacBytes, _ := io.ReadAll(respPAC.Body)
	respPAC.Body.Close()
	if !strings.Contains(string(pacBytes), "sso.stu.edu.cn") || !strings.Contains(string(pacBytes), "PROXY 127.0.0.1:18118") {
		t.Fatalf("expected direct-mode PAC to include sso.stu.edu.cn, got:\n%s", string(pacBytes))
	}

	// Clear disables cleanly
	reqClr, _ := http.NewRequest(http.MethodPost, base+"/sso/clear", bytes.NewBufferString(`{"disable":true}`))
	reqClr.Header.Set("X-Control-Token", "secret-token")
	respClr, err := http.DefaultClient.Do(reqClr)
	if err != nil || respClr.StatusCode != http.StatusOK {
		t.Fatalf("POST /sso/clear failed: %v", err)
	}
	respClr.Body.Close()
	if ssoMgr.HasCookies() || ssoMgr.ShouldInject("sso.stu.edu.cn", true) {
		t.Fatal("expected SSO cleared and disabled")
	}
}
