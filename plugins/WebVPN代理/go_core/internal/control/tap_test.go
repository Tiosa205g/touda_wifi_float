package control

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/tap"
	"stu-webvpn4all/internal/traffic"
)

func TestControlTapEndpointsAuthAndPAC(t *testing.T) {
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
	var ruleChanges atomic.Int32
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), nil, traffic.NewTracker(), Hooks{
		ControlToken: "secret-token",
		OnRuleChanged: func() {
			ruleChanges.Add(1)
		},
	})
	tapMgr := tap.NewManager()
	defer tapMgr.Close()
	srv.SetTapManager(tapMgr)
	if err := srv.Start(); err != nil {
		t.Fatalf("control.Start: %v", err)
	}
	defer srv.Stop()

	base := "http://" + srv.ListenAddr()

	// Missing token -> 403
	reqBad, _ := http.NewRequest(http.MethodPost, base+"/tap/register", bytes.NewBufferString(`{"id":"physics_lab"}`))
	respBad, err := http.DefaultClient.Do(reqBad)
	if err != nil {
		t.Fatalf("POST /tap/register without token: %v", err)
	}
	respBad.Body.Close()
	if respBad.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 without token, got %d", respBad.StatusCode)
	}

	// Non-loopback callback_url -> 400
	badURLPayload := `{"id":"physics_lab","enabled":true,"callback_url":"http://example.com:80/cb","rules":[{"id":"r1","hosts":["192.168.70.28"]}]}`
	reqSSRF, _ := http.NewRequest(http.MethodPost, base+"/tap/register", bytes.NewBufferString(badURLPayload))
	reqSSRF.Header.Set("Content-Type", "application/json")
	reqSSRF.Header.Set("X-Control-Token", "secret-token")
	respSSRF, err := http.DefaultClient.Do(reqSSRF)
	if err != nil {
		t.Fatalf("POST /tap/register SSRF check: %v", err)
	}
	respSSRF.Body.Close()
	if respSSRF.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for non-loopback callback_url, got %d", respSSRF.StatusCode)
	}

	// Valid registration
	payload := `{"id":"physics_lab","enabled":true,"direct_intercept":true,"allow_lan":false,"callback_url":"http://127.0.0.1:28999/tap/event","callback_token":"tap-cb-secret","rules":[{"id":"paper_xml","hosts":["192.168.70.28"],"path_contains":["FindPaperContentByPaperID"]},{"id":"report_score","hosts":["192.168.70.28"],"body_prefixes":["{\"Score\":"]}]}`
	reqOK, _ := http.NewRequest(http.MethodPost, base+"/tap/register", bytes.NewBufferString(payload))
	reqOK.Header.Set("Content-Type", "application/json")
	reqOK.Header.Set("X-Control-Token", "secret-token")
	respOK, err := http.DefaultClient.Do(reqOK)
	if err != nil {
		t.Fatalf("POST /tap/register: %v", err)
	}
	respOK.Body.Close()
	if respOK.StatusCode != http.StatusOK {
		t.Fatalf("expected 200, got %d", respOK.StatusCode)
	}
	if ruleChanges.Load() != 1 {
		t.Fatalf("expected OnRuleChanged called once, got %d", ruleChanges.Load())
	}

	// /status must include redacted tap info without callback_token
	respSt, err := http.Get(base + "/status")
	if err != nil {
		t.Fatalf("GET /status: %v", err)
	}
	rawSt, _ := io.ReadAll(respSt.Body)
	respSt.Body.Close()
	if strings.Contains(string(rawSt), "tap-cb-secret") {
		t.Fatalf("/status leaked callback_token: %s", string(rawSt))
	}
	var st map[string]any
	_ = json.Unmarshal(rawSt, &st)
	tapMap, _ := st["tap"].(map[string]any)
	if tapMap["enabled"] != true || tapMap["count"] != float64(1) {
		t.Fatalf("unexpected tap status: %+v", tapMap)
	}

	// Direct-mode PAC should include 192.168.70.28
	respPAC, err := http.Get(base + "/proxy.pac")
	if err != nil {
		t.Fatalf("GET /proxy.pac: %v", err)
	}
	pacBytes, _ := io.ReadAll(respPAC.Body)
	respPAC.Body.Close()
	if !strings.Contains(string(pacBytes), "192.168.70.28") || !strings.Contains(string(pacBytes), "PROXY 127.0.0.1:18118") {
		t.Fatalf("expected direct-mode PAC to include 192.168.70.28, got:\n%s", string(pacBytes))
	}

	// Unregister clears cleanly and notifies route change
	reqUnreg, _ := http.NewRequest(http.MethodPost, base+"/tap/unregister", bytes.NewBufferString(`{"id":"physics_lab"}`))
	reqUnreg.Header.Set("Content-Type", "application/json")
	reqUnreg.Header.Set("X-Control-Token", "secret-token")
	respUnreg, err := http.DefaultClient.Do(reqUnreg)
	if err != nil || respUnreg.StatusCode != http.StatusOK {
		t.Fatalf("POST /tap/unregister failed: err=%v status=%v", err, respUnreg)
	}
	respUnreg.Body.Close()
	if ruleChanges.Load() != 2 {
		t.Fatalf("expected OnRuleChanged called twice, got %d", ruleChanges.Load())
	}
	if got := tapMgr.DirectInterceptHosts(true); len(got) != 0 {
		t.Fatalf("expected empty direct hosts after unregister, got %v", got)
	}
}
