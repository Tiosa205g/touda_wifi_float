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
	"stu-webvpn4all/internal/traffic"
)

func TestControlPanelEndpoints(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.ControlPort = 0
		c.ProxyPort = 18118
		c.Mode = config.ModeCampus
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	tracker := traffic.NewTracker()
	authMgr := auth.NewManager(store, nil)
	srv := NewServer(store, caMgr, authMgr, nil, tracker, Hooks{})
	if err := srv.Start(); err != nil {
		t.Fatalf("control.Start: %v", err)
	}
	defer srv.Stop()

	base := "http://" + srv.ListenAddr()

	// 1. GET /
	resp, err := http.Get(base + "/")
	if err != nil {
		t.Fatalf("GET /: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != 200 || !strings.Contains(string(body), "STU WebVPN 代理控制面板") {
		t.Fatalf("unexpected index: status=%d", resp.StatusCode)
	}

	// 2. GET /ca.crt
	resp, err = http.Get(base + "/ca.crt")
	if err != nil {
		t.Fatalf("GET /ca.crt: %v", err)
	}
	caBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(caBytes), "BEGIN CERTIFICATE") {
		t.Fatalf("invalid CA PEM")
	}

	// 3. GET /clash-script.js（验证默认选中 STU-WebVPN-Auto、放行 webvpn_proxy.exe 且动态替换 ProxyPort）
	_ = store.Update(func(c *config.Config) {
		c.ProxyPort = 28118
	})
	resp, err = http.Get(base + "/clash-script.js")
	if err != nil {
		t.Fatalf("GET /clash-script.js: %v", err)
	}
	jsBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	jsStr := string(jsBytes)
	if !strings.Contains(jsStr, "STU-WebVPN") ||
		!strings.Contains(jsStr, "proxies: [AUTO_GROUP, \"DIRECT\", WEBVPN_NODE]") ||
		!strings.Contains(jsStr, "PROCESS-NAME,webvpn_proxy.exe,DIRECT") ||
		!strings.Contains(jsStr, "port: 28118") {
		t.Fatalf("unexpected clash script:\n%s", jsStr)
	}
	_ = store.Update(func(c *config.Config) {
		c.ProxyPort = 18118
	})

	// 4. POST /mode -> all, then GET /proxy.pac
	resp, err = http.Post(base+"/mode", "application/json", bytes.NewBufferString(`{"mode":"all"}`))
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("POST /mode failed: %v", err)
	}
	resp.Body.Close()

	resp, err = http.Get(base + "/proxy.pac")
	if err != nil {
		t.Fatalf("GET /proxy.pac: %v", err)
	}
	pacBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(pacBytes), "mode=all") || !strings.Contains(string(pacBytes), "PROXY 127.0.0.1:18118") {
		t.Fatalf("unexpected PAC: %s", string(pacBytes))
	}

	// 5. GET /status JSON & POST /settings (direct_passthrough / proxy_enabled)
	resp, err = http.Post(base+"/settings", "application/json", bytes.NewBufferString(`{"direct_passthrough":false,"use_upstream_proxy":true}`))
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("POST /settings failed: %v", err)
	}
	resp.Body.Close()

	resp, err = http.Get(base + "/status")
	if err != nil {
		t.Fatalf("GET /status: %v", err)
	}
	var st map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&st)
	resp.Body.Close()
	if st["is_local_client"] != true {
		t.Fatalf("expected is_local_client=true, got %v", st["is_local_client"])
	}
	cfgMap, _ := st["config"].(map[string]any)
	if cfgMap["direct_passthrough"] != false || cfgMap["use_upstream_proxy"] != true {
		t.Fatalf("unexpected config fields in /status: %+v", cfgMap)
	}

	// 6. GET /traffic 分项计数与轻量响应
	tracker.AddProxyUp(120)
	tracker.AddProxyDown(2048)
	tracker.AddDirectUp(30)
	tracker.AddDirectDown(512)
	resp, err = http.Get(base + "/traffic")
	if err != nil {
		t.Fatalf("GET /traffic: %v", err)
	}
	var trResp map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&trResp)
	resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("GET /traffic status=%d", resp.StatusCode)
	}
	if trResp["direct_passthrough"] != false {
		t.Fatalf("expected direct_passthrough=false in /traffic, got %+v", trResp["direct_passthrough"])
	}
	trMap, _ := trResp["traffic"].(map[string]any)
	if int(trMap["proxy_up_bytes"].(float64)) != 120 ||
		int(trMap["proxy_down_bytes"].(float64)) != 2048 ||
		int(trMap["direct_up_bytes"].(float64)) != 30 ||
		int(trMap["direct_down_bytes"].(float64)) != 512 ||
		int(trMap["up_bytes"].(float64)) != 150 ||
		int(trMap["down_bytes"].(float64)) != 2560 {
		t.Fatalf("unexpected /traffic payload: %+v", trMap)
	}
}
