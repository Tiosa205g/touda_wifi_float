package proxy

import (
	"bufio"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/router"
	"stu-webvpn4all/internal/tap"
	"stu-webvpn4all/internal/traffic"
)

func TestProxyTapWebVPNAndDirectCapture(t *testing.T) {
	xmlBody := `<Paper><Title><PaperName>示波器实验-3</PaperName></Title><Content></Content></Paper>`
	scoreBody := `{"Score":95,"Msg":"ok"}`
	otherBody := `{"Hello":"World"}`

	var lastAcceptEnc string
	var mu sync.Mutex
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		lastAcceptEnc = r.Header.Get("Accept-Encoding")
		mu.Unlock()
		switch r.URL.Path {
		case "/ExamYuXIAPI/FindPaperContentByPaperID":
			w.Header().Set("Content-Type", "text/xml; charset=utf-8")
			w.Header().Set("Content-Encoding", "gzip")
			zw := gzip.NewWriter(w)
			_, _ = zw.Write([]byte(xmlBody))
			_ = zw.Close()
		case "/ReportAPI/Submit":
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			_, _ = io.WriteString(w, scoreBody)
		default:
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			_, _ = io.WriteString(w, otherBody)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)
	var upPort int
	_, _ = fmt.Sscanf(upURL.Port(), "%d", &upPort)

	var evMu sync.Mutex
	var events []tap.Event
	evCh := make(chan struct{}, 8)
	cb := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var evt tap.Event
		if err := json.NewDecoder(r.Body).Decode(&evt); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		evMu.Lock()
		events = append(events, evt)
		evMu.Unlock()
		evCh <- struct{}{}
		w.WriteHeader(http.StatusOK)
	}))
	defer cb.Close()

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("twfid_for_tap_test")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = upPort
		c.KeepaliveInterval = 0
		c.DirectPassthrough = true
	})
	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager: %v", err)
	}
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	tapMgr := tap.NewManager()
	defer tapMgr.Close()
	if _, err := tapMgr.Register(tap.Registration{
		ID:              "physics_lab",
		Enabled:         true,
		DirectIntercept: true,
		AllowLAN:        false,
		CallbackURL:     cb.URL,
		CallbackToken:   "tap-tok",
		Rules: []tap.Rule{
			{
				ID:           "paper_xml",
				Hosts:        []string{"192.168.70.28", "127.0.0.1"},
				PathContains: []string{"FindPaperContentByPaperID"},
			},
			{
				ID:           "report_score",
				Hosts:        []string{"192.168.70.28", "127.0.0.1"},
				BodyPrefixes: []string{`{"Score":`},
			},
		},
	}); err != nil {
		t.Fatalf("tapMgr.Register: %v", err)
	}
	srv.SetTapManager(tapMgr)

	// 1. WebVPN mode captures gzipped XML and strips br/zstd from Accept-Encoding
	req1 := httptest.NewRequest(http.MethodPost, "http://192.168.70.28:7102/ExamYuXIAPI/FindPaperContentByPaperID", nil)
	req1.Host = "192.168.70.28:7102"
	req1.Header.Set("Accept-Encoding", "gzip, deflate, br, zstd")
	rr1 := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rr1, req1, store.Get(), "http", "192.168.70.28", 7102, true)
	if rr1.Code != http.StatusOK {
		t.Fatalf("WebVPN XML expected 200, got %d", rr1.Code)
	}
	mu.Lock()
	ae := lastAcceptEnc
	mu.Unlock()
	if strings.Contains(ae, "br") || strings.Contains(ae, "zstd") {
		t.Fatalf("expected br/zstd stripped for tapped request, got %q", ae)
	}

	// 2. Direct mode captures {"Score":95}
	req2 := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/ReportAPI/Submit", upPort), nil)
	req2.Host = fmt.Sprintf("127.0.0.1:%d", upPort)
	rr2 := httptest.NewRecorder()
	srv.forwardDirectWithClient(rr2, req2, "http", "127.0.0.1", upPort, true)
	if rr2.Code != http.StatusOK || rr2.Body.String() != scoreBody {
		t.Fatalf("Direct Score unexpected response: code=%d body=%s", rr2.Code, rr2.Body.String())
	}

	// 3. Non-matching response ignored
	req3 := httptest.NewRequest(http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/ReportAPI/Other", upPort), nil)
	req3.Host = fmt.Sprintf("127.0.0.1:%d", upPort)
	rr3 := httptest.NewRecorder()
	srv.forwardDirectWithClient(rr3, req3, "http", "127.0.0.1", upPort, true)
	if rr3.Code != http.StatusOK || rr3.Body.String() != otherBody {
		t.Fatalf("Direct Other unexpected response: code=%d body=%s", rr3.Code, rr3.Body.String())
	}

	// 4. LAN request isolated when AllowLAN=false
	reqLAN := httptest.NewRequest(http.MethodPost, "http://192.168.70.28:7102/ExamYuXIAPI/FindPaperContentByPaperID", nil)
	reqLAN.Host = "192.168.70.28:7102"
	rrLAN := httptest.NewRecorder()
	srv.forwardViaWebVPNWithClient(rrLAN, reqLAN, store.Get(), "http", "192.168.70.28", 7102, false)
	if rrLAN.Code != http.StatusOK {
		t.Fatalf("LAN XML expected 200 pass-through, got %d", rrLAN.Code)
	}

	for i := 0; i < 2; i++ {
		select {
		case <-evCh:
		case <-time.After(3 * time.Second):
			t.Fatalf("timed out waiting for tap event %d", i+1)
		}
	}
	time.Sleep(100 * time.Millisecond)

	evMu.Lock()
	if len(events) != 2 {
		evMu.Unlock()
		t.Fatalf("expected exactly 2 tap events, got %d: %+v", len(events), events)
	}
	byRule := map[string]tap.Event{}
	for _, e := range events {
		byRule[e.RuleID] = e
	}
	evMu.Unlock()
	pBytes, _ := base64.StdEncoding.DecodeString(byRule["paper_xml"].BodyBase64)
	if string(pBytes) != xmlBody {
		t.Fatalf("unexpected tapped XML: %q", string(pBytes))
	}
	sBytes, _ := base64.StdEncoding.DecodeString(byRule["report_score"].BodyBase64)
	if string(sBytes) != scoreBody {
		t.Fatalf("unexpected tapped Score: %q", string(sBytes))
	}

	// 5. Direct-mode routeTunnelConn intercepts plain HTTP inside tunnel for tapped host
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeDirect
		c.DirectPassthrough = true
	})
	clientSide, serverSide := net.Pipe()
	defer clientSide.Close()
	go srv.routeTunnelConn(serverSide, "127.0.0.1", upPort, store.Get(), router.RouteDirect, "CONNECT", true)

	rawReq := fmt.Sprintf("POST /ReportAPI/Submit HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\nContent-Length: 0\r\n\r\n", upPort)
	if _, err := clientSide.Write([]byte(rawReq)); err != nil {
		t.Fatalf("write tunnel req: %v", err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(clientSide), nil)
	if err != nil {
		t.Fatalf("read tunnel resp: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if string(body) != scoreBody {
		t.Fatalf("unexpected tunnel response body: %q", string(body))
	}
	select {
	case <-evCh:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for tunnel direct-intercept tap event")
	}
}
