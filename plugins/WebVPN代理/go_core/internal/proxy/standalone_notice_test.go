package proxy

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/traffic"
)

func TestStandaloneNoticePageNoTWFID(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.ControlPort = 18119
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	authMgr := auth.NewManager(store, nil) // no relogin callback => standalone
	srv := NewServer(store, caMgr, authMgr, traffic.NewTracker())

	req := httptest.NewRequest(http.MethodGet, "http://www.stu.edu.cn/", nil)
	req.Host = "www.stu.edu.cn"
	rr := httptest.NewRecorder()
	srv.forwardViaWebVPN(rr, req, store.Get(), "http", "www.stu.edu.cn", 80)

	if rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503, got %d", rr.Code)
	}
	body := rr.Body.String()
	if !strings.Contains(body, "独立运行模式") {
		t.Fatalf("expected standalone wording in 503 page, got:\n%s", body)
	}
	if strings.Contains(body, "Touda WiFi") {
		t.Fatalf("standalone 503 page should not mention Touda WiFi, got:\n%s", body)
	}
}
